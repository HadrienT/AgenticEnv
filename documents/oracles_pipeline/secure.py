"""Security gate for downloaded PDFs, run before any parser opens them.

A PDF passes when it starts with %PDF, is under the size cap, MuPDF opens it without
error, and, once every stream is decompressed (`mutool clean -d`, so object streams
cannot hide a key), it holds no active content: JavaScript, launch actions, embedded
files, rich media or XFA forms. /OpenAction and /AA are only rejected when they point
at one of those; on their own they mostly set the initial view. Failures are moved to
the quarantine directory with the reason, never deleted.

Usage: python secure.py <pdf-dir> <quarantine-dir> <report.jsonl>
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_BYTES = 200 * 1024 * 1024
STREAM_RE = re.compile(rb"stream\r?\n.*?endstream", re.DOTALL)
ACTIVE = {
    "javascript": re.compile(rb"/(JavaScript|JS)\b"),
    "launch": re.compile(rb"/Launch\b"),
    "embedded_file": re.compile(rb"/EmbeddedFiles?\b"),
    "rich_media": re.compile(rb"/RichMedia\b"),
    "xfa": re.compile(rb"/XFA\b"),
    "submit_form": re.compile(rb"/SubmitForm\b"),
    "import_data": re.compile(rb"/ImportData\b"),
    "uri_action": re.compile(rb"/S\s*/URI\b"),
}
# Plain links (/URI) are common and harmless to a parser; reported, not rejected.
REPORT_ONLY = {"uri_action"}


def check(path: Path) -> dict:
    row: dict = {"file": path.name, "bytes": path.stat().st_size, "findings": []}
    with path.open("rb") as f:
        if f.read(5) != b"%PDF-":
            return {**row, "ok": False, "reason": "not a PDF (bad header)"}
    if row["bytes"] > MAX_BYTES:
        return {**row, "ok": False, "reason": f"larger than {MAX_BYTES} bytes"}
    info = subprocess.run(
        ["mutool", "info", str(path)], capture_output=True, text=True, timeout=120
    )
    if info.returncode != 0:
        return {**row, "ok": False, "reason": f"MuPDF cannot open it: {info.stderr[-300:]}"}
    pages = re.search(r"Pages:\s*(\d+)", info.stdout)
    row["pages"] = int(pages.group(1)) if pages else None
    if not row["pages"]:
        return {**row, "ok": False, "reason": "no pages"}
    if "Encrypt" in info.stdout:
        row["findings"].append("encrypted")
    with tempfile.TemporaryDirectory() as tmp:
        clean = Path(tmp) / "clean.pdf"
        done = subprocess.run(
            ["mutool", "clean", "-d", str(path), str(clean)],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if done.returncode != 0 or not clean.exists():
            return {**row, "ok": False, "reason": f"cannot decompress: {done.stderr[-300:]}"}
        # Keys are only meaningful in object dictionaries: stream data (images, fonts)
        # can contain the bytes "/JS" by chance. A script kept in a stream is still
        # declared by a /JS or /JavaScript key in its dictionary, which stays visible.
        body = STREAM_RE.sub(b"stream endstream", clean.read_bytes())
    blocking = []
    for name, pattern in ACTIVE.items():
        count = len(pattern.findall(body))
        if count:
            row["findings"].append(f"{name}x{count}")
            if name not in REPORT_ONLY:
                blocking.append(name)
    if blocking:
        return {**row, "ok": False, "reason": "active content: " + ", ".join(blocking)}
    return {**row, "ok": True}


def main() -> None:
    pdf_dir, quarantine, report = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    quarantine.mkdir(parents=True, exist_ok=True)
    seen = set()
    if report.exists():
        # Only files that passed are skipped. A failed file was moved to quarantine, so
        # one back in the PDF directory is a new copy (from scrub.py) and is checked again.
        seen = {
            row["file"] for row in map(json.loads, report.read_text().splitlines()) if row["ok"]
        }
    with report.open("a") as out:
        for path in sorted(pdf_dir.glob("*.pdf")):
            if path.name in seen:
                continue
            row = check(path)
            if not row["ok"]:
                target = quarantine / path.name
                if target.exists():  # keep the first quarantined copy, the original
                    target = quarantine / f"{path.stem}.rejected-again.pdf"
                shutil.move(str(path), target)
            out.write(json.dumps(row) + "\n")
            print(
                ("OK   " if row["ok"] else "FAIL ") + path.name,
                row.get("reason", ""),
                row["findings"],
            )


if __name__ == "__main__":
    main()
