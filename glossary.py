#!/usr/bin/env python3

from __future__ import annotations

from pathlib import Path
from dataclasses import dataclass
import re
import unicodedata
import html
from collections import Counter, defaultdict
import pypandoc


# ----------------------------
# Config knobs
# ----------------------------

VOCAB_TXT = Path("glossary.dat")
CHAPTERS_DIR = Path("chapters")
OUT_EPUB = Path("thrasymachus.epub")
CSS_FILE = Path("epub.css")

# Percentage of *types* (unique word-forms) to consider "rare"
RARE_TYPE_PERCENT = 0.30

# Only link the first occurrence of a chosen word per chapter
LINK_FIRST_OCCURRENCE_PER_CHAPTER = True

# Hard cap on number of linked words per chapter (prevents link-confetti)
MAX_LINKS_PER_CHAPTER = 35

# Optional stoplist (forms you never want linked even if rare and in vocab)
STOPLIST = {
    "καί", "δέ", "ὁ", "ἡ", "τό", "τοῦ", "τῆς", "τὸ", "τὴν", "τὸν", "τῶν",
    "ἐν", "εἰς", "πρός", "ἀλλά", "γάρ", "μέν", "οὐ", "οὐκ", "οὐχ",
}

# ----------------------------
# Unicode + tokenization helpers
# ----------------------------

# Greek + Greek Extended blocks; include combining marks via normalization
GREEK_RE = re.compile(r"[\u0370-\u03FF\u1F00-\u1FFF]+")

def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)

def greek_tokens(text: str) -> list[str]:
    """Extract Greek-ish tokens from text."""
    text = nfc(text)
    return GREEK_RE.findall(text)

def strip_accents(s: str) -> str:
    """Remove diacritics for id generation (not for display)."""
    nfd = unicodedata.normalize("NFD", s)
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")

def slug_id(term: str) -> str:
    """
    Generate a stable-ish HTML id for a Greek term:
    remove accents, keep letters/numbers/underscore, dash otherwise.
    """
    base = strip_accents(nfc(term)).lower()
    base = re.sub(r"[^\w]+", "-", base, flags=re.UNICODE).strip("-")
    return base or "term"


# ----------------------------
# Vocab parsing + glossary
# ----------------------------

@dataclass(frozen=True)
class VocabEntry:
    term: str
    definition: str
    gid: str

def parse_vocab_pairs(path: Path) -> dict[str, VocabEntry]:
    """
    Parse a two-line-pairs vocab file:
        word
        definition
        word
        definition
    Returns mapping from term (NFC) -> entry.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    # keep non-empty lines, but don't accidentally shift pairs by dropping definition blanks;
    # instead treat a blank definition as valid.
    cleaned = [nfc(l.rstrip("\n")) for l in lines]
    entries: dict[str, VocabEntry] = {}
    seen_ids: set[str] = set()

    i = 0
    while i < len(cleaned):
        term = cleaned[i].strip()
        if not term:
            i += 1
            continue
        if i + 1 >= len(cleaned):
            break
        defi = cleaned[i + 1].strip()
        gid = slug_id(term)
        # avoid id collisions
        gid0 = gid
        k = 2
        while gid in seen_ids:
            gid = f"{gid0}-{k}"
            k += 1
        seen_ids.add(gid)
        term_n = nfc(term)
        entries[term_n] = VocabEntry(term=term_n, definition=defi, gid=gid)
        i += 2

    return entries

def make_glossary_markdown(entries: dict[str, VocabEntry]) -> str:
    """
    Build a Pandoc-friendly markdown glossary.
    We use headings with explicit {#id} anchors so we can link to them.
    """
    # Sort by accent-stripped lowercase for nicer ordering
    def sort_key(e: VocabEntry) -> str:
        return strip_accents(e.term).lower()

    items = sorted(entries.values(), key=sort_key)

    out = []
    out.append("# Vocabulary\n")
    out.append("Tap linked words in the text to jump here.\n")

    for e in items:
        # heading with anchor: ### έρωτᾷ {#erotai}
        # Use raw term (Greek) as heading text; id is ASCII-ish
        out.append(f"### {e.term} {{#{e.gid}}}\n")
        out.append(f"{e.definition}\n")

    return "\n".join(out)

# ----------------------------
# Link injection into markdown
# ----------------------------

def choose_rare_terms(
    chapters_text: list[str],
    vocab: dict[str, VocabEntry],
    rare_type_percent: float,
) -> set[str]:
    """
    Compute wordform frequencies over the whole book, then choose the rarest X% of types,
    *restricted to terms present in vocab* and not in STOPLIST.
    Returns a set of terms (NFC) to link.
    """
    freq = Counter()
    for txt in chapters_text:
        for tok in greek_tokens(txt):
            t = nfc(tok)
            freq[t] += 1

    # Restrict to terms that exist in vocab (so we can link them)
    candidates = [t for t in freq if t in vocab and t not in STOPLIST]

    if not candidates:
        return set()

    # Sort by (frequency asc, then length desc as tie-breaker so longer rare forms get preference)
    candidates.sort(key=lambda t: (freq[t], -len(t)))

    # Choose rarest X% of TYPES (unique forms)
    k = max(1, int(len(candidates) * rare_type_percent))
    chosen = set(candidates[:k])
    return chosen

def inject_links_into_markdown(
    md: str,
    vocab: dict[str, VocabEntry],
    link_terms: set[str],
    per_chapter_first_only: bool = True,
    cap: int = 35,
) -> str:
    """
    Wrap selected tokens in markdown links to glossary anchors.
    We avoid linking inside existing markdown links/code blocks naively by doing a light heuristic:
      - skip fenced code blocks
      - skip inline code spans
      - skip already-linked text [..](..)
    This is not a full markdown parser, but works well for normal prose chapters.
    """
    md = nfc(md)

    # Split by fenced code blocks and leave code blocks untouched
    parts = re.split(r"(^```.*?$.*?^```$)", md, flags=re.M | re.S)
    linked = []
    already_linked_this_chapter: set[str] = set()
    links_used = 0

    # regex to find greek tokens not immediately part of a larger greek token
    token_re = GREEK_RE

    def should_link(tok: str) -> bool:
        nonlocal links_used
        t = nfc(tok)
        if t not in link_terms:
            return False
        if t not in vocab:
            return False
        if links_used >= cap:
            return False
        if per_chapter_first_only and t in already_linked_this_chapter:
            return False
        return True

    # protect inline code and existing markdown links by temporarily masking them
    INLINE_CODE_RE = re.compile(r"`[^`]*`")
    MD_LINK_RE = re.compile(r"\[[^\]]*\]\([^)]+\)")

    for idx, chunk in enumerate(parts):
        if chunk.startswith("```"):
            linked.append(chunk)
            continue

        masks: list[str] = []
        def mask(m):
            masks.append(m.group(0))
            return f"@@MASK{len(masks)-1}@@"

        masked = INLINE_CODE_RE.sub(mask, chunk)
        masked = MD_LINK_RE.sub(mask, masked)

        def repl(m: re.Match) -> str:
            nonlocal links_used
            tok = m.group(0)
            if not should_link(tok):
                return tok
            entry = vocab[nfc(tok)]
            # markdown link to glossary heading anchor
            # Pandoc will resolve #id within same book
            url = f"#${entry.gid}"  # placeholder; we'll fix after
            # IMPORTANT: Pandoc internal links are "#id" (no filename needed if same doc),
            # but because glossary is a separate markdown file, Pandoc generally merges them into one.
            # "#id" works after merge, so we use that:
            url = f"#{entry.gid}"
            already_linked_this_chapter.add(nfc(tok))
            links_used += 1
            return f"[{tok}]({url})"

        processed = token_re.sub(repl, masked)

        # unmask
        for i, orig in enumerate(masks):
            processed = processed.replace(f"@@MASK{i}@@", orig)

        linked.append(processed)

    return "".join(linked)


# ----------------------------
# Pipeline
# ----------------------------

def main() -> None:
    chapters = sorted(
        CHAPTERS_DIR.glob("chapter_*.md"),
        key=lambda p: int(p.stem.split("_")[1]),
    )

    vocab = parse_vocab_pairs(VOCAB_TXT)

    chapters_text = [p.read_text(encoding="utf-8") for p in chapters]
    link_terms = choose_rare_terms(
        chapters_text=chapters_text,
        vocab=vocab,
        rare_type_percent=RARE_TYPE_PERCENT,
    )

    # preprocess into a build/ directory so you never modify originals
    build_dir = Path("build")
    build_dir.mkdir(exist_ok=True)

    processed_chapters = []
    for p in chapters:
        md = p.read_text(encoding="utf-8")
        new_md = inject_links_into_markdown(
            md,
            vocab=vocab,
            link_terms=link_terms,
            per_chapter_first_only=LINK_FIRST_OCCURRENCE_PER_CHAPTER,
            cap=MAX_LINKS_PER_CHAPTER,
        )
        outp = build_dir / p.name
        outp.write_text(new_md, encoding="utf-8")
        processed_chapters.append(outp)

    # write glossary as final "chapter"
    glossary_md = build_dir / "glossary.md"
    glossary_md.write_text(make_glossary_markdown(vocab), encoding="utf-8")

    # Put glossary at end; you can also put it at beginning
    inputs = [str(p) for p in processed_chapters] + [str(glossary_md)]

    pypandoc.convert_file(
        inputs,
        to="epub",
        outputfile=str(OUT_EPUB),
        extra_args=[
            "--split-level=6",
            "--toc",
            "--toc-depth=2",
            "--metadata=title:Thrasymachus",
            f"--css={CSS_FILE}",
            "--metadata=lang:grc",
        ],
    )

    print(f"Built {OUT_EPUB} with glossary and linked rare terms.")
    print(f"Linked term set size (types): {len(link_terms)} / vocab entries: {len(vocab)}")


if __name__ == "__main__":
    main()
