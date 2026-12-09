"""Publish converted documents into the documents tree and update the manifest.

For every converted document that is not excluded: the secured PDF goes to
`oracles/<doc_key>.pdf` and its Markdown to `oracles/md/<doc_key>.md`, and the manifest
entry points at the Markdown, so correcting a value after review is an edit of that
file and a re-ingest. Each entry gets a comment saying where the PDF came from and how
many table values are still unconfirmed; entries still missing say why.
Existing files are never overwritten.

Usage: python finalize.py <staging-dir> <manifest.yaml> <documents-dir> [--exclude KEY=REASON ...]
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import date
from pathlib import Path

import yaml


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("staging", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("documents", type=Path)
    parser.add_argument("--exclude", action="append", default=[])
    args = parser.parse_args()
    excluded = dict(item.split("=", 1) for item in args.exclude)
    today = date.today().isoformat()

    fetch: dict[str, dict] = {}
    for line in (args.staging / "fetch-results.jsonl").read_text().splitlines():
        row = json.loads(line)
        fetch[row["doc_key"]] = row
    secure = {
        json.loads(line)["file"][:-4]: json.loads(line)
        for line in (args.staging / "secure-report.jsonl").read_text().splitlines()
    }
    summary = {
        row["doc_key"]: row
        for row in json.loads((args.staging / "convert-summary.json").read_text())
    }

    text = args.manifest.read_text()
    entries = yaml.safe_load(text)["documents"]
    published, missing = [], []
    for entry in entries:
        key = entry["doc_key"]
        md = args.staging / "md" / f"{key}.md"
        pdf = args.staging / "pdf" / f"{key}.pdf"
        conv = summary.get(key, {})
        if key in excluded:
            note = f"not ingested: {excluded[key]}"
        elif conv.get("status") == "converted" and md.exists() and secure.get(key, {}).get("ok"):
            target_pdf = args.documents / "oracles" / f"{key}.pdf"
            target_md = args.documents / "oracles" / "md" / f"{key}.md"
            target_md.parent.mkdir(parents=True, exist_ok=True)
            for src, dst in ((pdf, target_pdf), (md, target_md)):
                if not dst.exists():
                    shutil.copy2(src, dst)
            source = fetch.get(key, {}).get("source", "unknown source")
            doubts = conv.get("doubts", 0) + conv.get("unchecked_tables", 0)
            note = (
                f"fetched {today} from {source}; PDF at oracles/{key}.pdf; "
                f"tables read by MinerU VLM and pipeline, {conv.get('numbers', 0)} values, "
                f"{doubts} unconfirmed"
            )
            entry_head = rf"(\n  - doc_key: {re.escape(key)}\n(?:    .*\n)*?    path: )"
            text = re.sub(
                entry_head + rf"oracles/{re.escape(key)}\.pdf",
                rf"\g<1>oracles/md/{key}.md",
                text,
                count=1,
            )
            published.append(key)
        else:
            row = fetch.get(key, {})
            reason = row.get("reason") or "not converted"
            note = f"still missing ({today}): {reason[:120]}"
            missing.append(key)
        text = text.replace(
            f"\n  - doc_key: {key}\n", f"\n  # Status: {note}\n  - doc_key: {key}\n", 1
        )
    args.manifest.write_text(text)
    print(f"published {len(published)}, still missing {len(missing)}, excluded {len(excluded)}")


if __name__ == "__main__":
    main()
