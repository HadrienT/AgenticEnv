"""Fetch the PDFs of a kbase manifest with scihub-cli: Sci-Hub first (it more often has
the published version), then the open-access sources. Resumable; one JSON line per entry.

Usage (from ~/scihub-cli): uv run python fetch.py <manifest.yaml> <staging-dir>
"""

from __future__ import annotations

import json
import logging
import shutil
import sys
import time
from pathlib import Path

import yaml
from scihub_cli.client import SciHubClient
from scihub_cli.core.source_manager import SourceManager
from scihub_cli.sources.scihub_source import SciHubSource

PAUSE_S = 15  # between papers: Sci-Hub shows a verification page to fast clients
BLOCKED_RETRY_S = 90


def make_clients(tmp_dir: Path) -> tuple[SciHubClient, SciHubClient]:
    """Fresh clients per paper, so one blocked request does not blacklist every mirror."""
    full = SciHubClient(output_dir=str(tmp_dir), retries=2)
    scihub = SciHubSource(
        mirror_manager=full.mirror_manager,
        parser=full.parser,
        doi_processor=full.doi_processor,
        downloader=full.downloader,
    )
    scihub_only = SciHubClient(
        output_dir=str(tmp_dir),
        downloader=full.downloader,
        mirror_manager=full.mirror_manager,
        source_manager=SourceManager([scihub], enable_year_routing=False),
    )
    return scihub_only, full


def identifier_of(entry: dict) -> str | None:
    url = (entry.get("source_url") or "").strip()
    if "doi.org/10." in url:
        return url.split("doi.org/", 1)[1]
    if url.lower().endswith(".pdf") or "/bitstream/" in url:
        return url
    return None


def main() -> None:
    manifest, staging = Path(sys.argv[1]), Path(sys.argv[2])
    pdf_dir, tmp_dir = staging / "pdf", staging / "tmp"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    results_path = staging / "fetch-results.jsonl"
    # The last line of a doc_key wins; rerunning retries what is still missing.
    last: dict[str, dict] = {}
    if results_path.exists():
        for line in results_path.read_text().splitlines():
            row = json.loads(line)
            last[row["doc_key"]] = row
    done = {
        key
        for key, row in last.items()
        if row["status"] == "downloaded" or row.get("identifier") is None
    }
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")

    entries = yaml.safe_load(manifest.read_text())["documents"]
    with results_path.open("a") as out:
        for i, entry in enumerate(entries, 1):
            key = entry["doc_key"]
            if key in done:
                continue
            ident = identifier_of(entry)
            row = {"doc_key": key, "identifier": ident, "doc_type": entry.get("doc_type")}
            if ident is None:
                row.update(status="missing", reason="no DOI or direct PDF link")
            else:
                started = time.monotonic()
                attempts = []
                result = None
                scihub_only, full = make_clients(tmp_dir)
                plan = [("scihub", scihub_only), ("open-access", full)]
                if not ident.startswith("10."):
                    plan = [("direct", full)]
                for label, client in plan:
                    result = client.download_paper(ident)
                    attempts.append({"via": label, "ok": result.success, "error": result.error})
                    if not result.success and label == "scihub":
                        time.sleep(BLOCKED_RETRY_S)
                        scihub_only, full = make_clients(tmp_dir)
                        result = scihub_only.download_paper(ident)
                        attempts.append(
                            {"via": "scihub-retry", "ok": result.success, "error": result.error}
                        )
                    if result.success:
                        break
                row["attempts"] = attempts
                row["seconds"] = round(time.monotonic() - started, 1)
                if result is not None and result.success and result.file_path:
                    target = pdf_dir / f"{key}.pdf"
                    shutil.move(result.file_path, target)
                    row.update(
                        status="downloaded",
                        source=result.source,
                        url=result.download_url,
                        bytes=target.stat().st_size,
                    )
                else:
                    row.update(status="missing", reason=result.error if result else "no attempt")
            out.write(json.dumps(row) + "\n")
            out.flush()
            print(
                f"[{i}/{len(entries)}] {key}: {row['status']} {row.get('source', '')}", flush=True
            )
            if ident is not None:
                time.sleep(PAUSE_S)


if __name__ == "__main__":
    main()
