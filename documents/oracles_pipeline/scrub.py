"""Neutralise a quarantined PDF after a human looked at its active content: rebuild it
from its pages only (no links, annotations, catalog name trees, scripts or attached
files) into the PDF directory, for `secure.py` to check again. The original stays in
quarantine under its name; the rebuilt copy is what gets parsed.

Usage: python scrub.py <quarantined.pdf> <pdf-dir>
"""

import sys
from pathlib import Path

import pymupdf

source, out_dir = Path(sys.argv[1]), Path(sys.argv[2])
original = pymupdf.open(source)
rebuilt = pymupdf.open()
rebuilt.insert_pdf(original, links=False, annots=False, widgets=False)
for page in rebuilt:
    for annot in list(page.annots() or []):
        page.delete_annot(annot)
rebuilt.save(out_dir / source.name, garbage=4, deflate=True)
print(f"rebuilt {source.name}: {rebuilt.page_count} pages")
