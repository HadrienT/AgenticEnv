"""Put hand-downloaded PDFs into a staging pdf/ folder under their manifest doc_key.

A file is matched to a manifest entry, in this order, by:
  1. its name: <doc_key>.pdf;
  2. the last path segment of the entry's source_url (e.g. rnoti-p458.pdf, uppal.pdf);
  3. an SSRN download name: SSRN-id<abstract>.pdf, matched against an SSRN source_url.
Files that match nothing are listed, so they can be renamed to <doc_key>.pdf. Only real PDFs
(%PDF header) are copied; an existing staged file is kept unless --force is given. Books are
skipped: they go to documents/Books/ and raw/<doc_key>.md (see the p2-manual manifest).

    python3 documents/oracles_pipeline/stage_downloads.py ~/Downloads/backtest --dry-run
    python3 documents/oracles_pipeline/stage_downloads.py ~/Downloads/backtest
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import yaml

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MANIFESTS = [
    ROOT / "documents/manifest-quant-backtest-manual.yaml",
    ROOT / "documents/manifest-quant-backtest-p2-manual.yaml",
]
DEFAULT_STAGING = Path("/srv/knowledge/documents/_staging/backtest")
SSRN_ID = re.compile(r"ssrn[-_.]?(?:id)?[-_]?(\d{5,})", re.IGNORECASE)


def ssrn_abstract(url: str) -> str | None:
    """The SSRN abstract number of a source_url, if it is an SSRN address."""
    parsed = urlparse(url)
    if "ssrn" not in parsed.netloc and "10.2139/ssrn" not in url:
        return None
    for value in parse_qs(parsed.query).get("abstract_id", []):
        return value
    match = re.search(r"(?:abstract=|ssrn\.)(\d+)", url)
    return match.group(1) if match else None


def load_entries(manifests: list[Path]) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for manifest in manifests:
        entries.extend(yaml.safe_load(manifest.read_text())["documents"])
    return entries


def build_index(entries: list[dict[str, object]]) -> dict[str, str]:
    """Lower-cased file name (or 'ssrn:<n>') -> doc_key."""
    index: dict[str, str] = {}
    for entry in entries:
        key = str(entry["doc_key"])
        index[f"{key}.pdf".lower()] = key
        url = str(entry.get("source_url") or "")
        if not url:
            continue
        name = unquote(Path(urlparse(url).path).name)
        if name.lower().endswith(".pdf"):
            index.setdefault(name.lower(), key)
        abstract = ssrn_abstract(url)
        if abstract:
            index[f"ssrn:{abstract}"] = key
    return index


def match(path: Path, index: dict[str, str]) -> str | None:
    name = path.name.lower()
    if name in index:
        return index[name]
    found = SSRN_ID.search(name)
    if found:
        return index.get(f"ssrn:{found.group(1)}")
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("downloads", type=Path, help="folder holding the downloaded PDFs")
    parser.add_argument("--staging", type=Path, default=DEFAULT_STAGING)
    parser.add_argument(
        "--manifest", type=Path, action="append", help="default: both backtest *-manual.yaml"
    )
    parser.add_argument("--dry-run", action="store_true", help="show what would be copied")
    parser.add_argument("--force", action="store_true", help="replace a PDF already in staging")
    args = parser.parse_args()

    entries = load_entries(args.manifest or DEFAULT_MANIFESTS)
    books = {str(e["doc_key"]) for e in entries if e.get("doc_type") == "book"}
    index = build_index(entries)
    target_dir = args.staging / "pdf"

    copied, skipped, unmatched, not_pdf = [], [], [], []
    seen: dict[str, Path] = {}
    for path in sorted(p for p in args.downloads.iterdir() if p.is_file()):
        key = match(path, index)
        if key is None:
            unmatched.append(path.name)
            continue
        if key in books:
            skipped.append(f"{path.name} -> {key} (book: goes to documents/Books/)")
            continue
        with path.open("rb") as handle:
            if handle.read(5) != b"%PDF-":
                not_pdf.append(f"{path.name} -> {key}")
                continue
        if key in seen:
            skipped.append(f"{path.name} -> {key} (already matched by {seen[key].name})")
            continue
        seen[key] = path
        target = target_dir / f"{key}.pdf"
        if target.exists() and not args.force:
            skipped.append(f"{path.name} -> {key} (already staged, --force to replace)")
            continue
        if not args.dry_run:
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        copied.append(f"{path.name} -> {target}")

    verb = "would copy" if args.dry_run else "copied"
    for title, items in [
        (verb, copied),
        ("skipped", skipped),
        ("not a PDF (HTML error page?)", not_pdf),
        ("unmatched: rename to <doc_key>.pdf", unmatched),
    ]:
        if items:
            print(f"\n{title} ({len(items)}):")
            print("\n".join(f"  {item}" for item in items))

    staged = {p.stem for p in target_dir.glob("*.pdf")} if target_dir.exists() else set()
    missing = [
        str(e["doc_key"])
        for e in entries
        if e["doc_key"] not in books and e["doc_key"] not in staged and e["doc_key"] not in seen
    ]
    print(f"\nstill missing in {target_dir} ({len(missing)} papers, books not counted):")
    print("\n".join(f"  {key}" for key in missing))
    return 1 if not_pdf else 0


if __name__ == "__main__":
    sys.exit(main())
