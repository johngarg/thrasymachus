#!/usr/bin/env python3

from pathlib import Path
import pypandoc

chapters = sorted(
    Path("chapters/").glob("chapter_*.md"),
    key=lambda p: int(p.stem.split("_")[1])
)

pypandoc.convert_file(
    [str(p) for p in chapters],
    to="epub",
    outputfile="thrasymachus.epub",
    extra_args=[
        "--toc",
        "--metadata=title:Thrasymachus",
        "--css=epub.css",
        "--metadata=lang:grc",
    ],
)
