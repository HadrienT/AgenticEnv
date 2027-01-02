#!/usr/bin/env python3
"""Write the two buy-side manifests from the results.json of fetch_open.py: what was
downloaded, and what a person has to fetch, with its official address. References of lot M
already have an entry in an older manifest and are left out.

    uv run python documents/buy_side_pipeline/build_manifests.py <report>/results.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent.parent
HEAD_OPEN = """\
# Buy-side references (2027-01-02) with an open copy, downloaded by
# documents/buy_side_pipeline/fetch_open.py. Paths are relative to AGX_PATHS_DOCUMENTS_DIR.
# Often a working paper: the published version can differ. Parsed through MinerU.
#
#   uv run kbase ingest --target documents/manifest-quant-buy-side.yaml

"""
HEAD_MANUAL = """\
# Buy-side references (2027-01-02) without an open copy that a script may take: a person
# downloads each one. Put the PDF at its `path`, then ingest (missing files are skipped).
#
#   uv run kbase ingest --target documents/manifest-quant-buy-side-manual.yaml

"""


def address(r: dict[str, Any]) -> str:
    return str(
        r.get("ssrn")
        or r.get("doi")
        or r.get("nber")
        or next((s for s in r.get("seeds", []) if s.startswith("http")), "")
    )


def entry(r: dict[str, Any]) -> dict[str, Any]:
    fetched = r["status"] == "fetched"
    return {
        "doc_key": r["key"],
        "path": f"classics/{r['key']}.pdf",
        "title": r["title"],
        "authors": r.get("authors") or [r["author"]],
        "year": r["year"],
        "doc_type": "research_paper",
        "topic": r["topic"],
        "source_url": r["url"] if fetched else address(r),
        "license": "open copy on the site of source_url; local copy, not redistributed"
        if fetched
        else "to be downloaded by a person; local copy, not redistributed",
    }


def main() -> None:
    results = [r for r in json.loads(Path(sys.argv[1]).read_text()).values() if "author" in r]
    results = [r for r in results if r["lot"] != "M"]
    for name, head, keep in (
        ("manifest-quant-buy-side.yaml", HEAD_OPEN, True),
        ("manifest-quant-buy-side-manual.yaml", HEAD_MANUAL, False),
    ):
        documents = [entry(r) for r in results if (r["status"] == "fetched") is keep]
        body = yaml.safe_dump(
            {"collection": "quant", "documents": documents},
            sort_keys=False,
            allow_unicode=True,
            width=100,
        )
        (HERE / name).write_text(head + body)
        print(name, len(documents))


if __name__ == "__main__":
    main()
