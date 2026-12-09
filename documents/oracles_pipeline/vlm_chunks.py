"""VLM table reading in small chunks, for documents whose whole-document VLM run froze
the MinerU server or hit the client's 1 h timeout (2026-12-08/09).

For each document, its table-page PDF (work/tables-pdf or work/tables-pdf-held) is cut
into chunks of CHUNK pages, each sent to a persistent mineru-api on one GPU with a
timeout. A chunk that times out or fails restarts the server and is retried page by
page; a page that still fails gets an empty reading, so convert.py `merge` keeps the
pipeline table for it. The pages are reassembled into
work/vlm/<key>/vlm/<key>_content_list_v2.json, the file `merge` reads, with absolute
image paths.

Usage: python vlm_chunks.py <staging-dir> <gpu> <port> <key> [<key> ...]
The MinerU server log goes to <staging-dir>/vlm-chunks-gpu<gpu>.mineru.log.
Run with pymupdf available (uv run --project ~/scihub-cli).
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

import pymupdf

BIN = Path.home() / "AgenticEnv" / ".mineru-venv" / "bin"
CHUNK = 4
SECONDS_PER_PAGE = 240
MIN_TIMEOUT = 300


class Server:
    def __init__(self, gpu: str, port: int, log: Path) -> None:
        self.gpu, self.port, self.log = gpu, port, log
        self.proc: subprocess.Popen | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        env = {
            **os.environ,
            "CUDA_VISIBLE_DEVICES": self.gpu,
            "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
            "MINERU_API_MAX_CONCURRENT_REQUESTS": "1",
        }
        env.pop("VIRTUAL_ENV", None)
        out = self.log.open("a")
        self.proc = subprocess.Popen(
            [
                str(BIN / "mineru-api"),
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--enable-vlm-preload",
                "true",
            ],
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        for _ in range(600):
            try:
                with urllib.request.urlopen(f"{self.url}/health", timeout=5) as r:
                    if json.loads(r.read()).get("status") == "healthy":
                        return
            except Exception:
                pass
            if self.proc.poll() is not None:
                raise RuntimeError(f"mineru-api exited {self.proc.returncode}")
            time.sleep(2)
        raise RuntimeError("mineru-api never became healthy")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(30)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        self.proc = None

    def restart(self) -> None:
        self.stop()
        time.sleep(5)
        self.start()


def say(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def read_chunk(server: Server, pdf: Path, out: Path, log: Path) -> list | None:
    """VLM reading of one chunk PDF, one list of blocks per page; None on failure."""
    pages = pymupdf.open(pdf).page_count
    shutil.rmtree(out, ignore_errors=True)
    timeout = max(MIN_TIMEOUT, SECONDS_PER_PAGE * pages)
    with log.open("a") as fh:
        client = subprocess.Popen(
            [
                str(BIN / "mineru"),
                "-p",
                str(pdf),
                "-o",
                str(out),
                "-b",
                "vlm-engine",
                "--api-url",
                server.url,
            ],
            env={k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"},
            stdout=fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            client.wait(timeout)
        except subprocess.TimeoutExpired:
            os.killpg(client.pid, signal.SIGKILL)
            client.wait()
            say(f"  timeout after {timeout}s: {pdf.name}")
            return None
    found = sorted(out.glob(f"*/*/{pdf.stem}_content_list_v2.json")) + sorted(
        out.glob(f"*/{pdf.stem}_content_list_v2.json")
    )
    if client.returncode != 0 or not found:
        say(f"  failed (exit {client.returncode}): {pdf.name}")
        return None
    source = found[0]
    result = json.loads(source.read_text())
    for blocks in result:
        for b in blocks:
            content = b.get("content")
            image = content.get("image_source") if isinstance(content, dict) else None
            if isinstance(image, dict) and image.get("path"):
                image["path"] = str((source.parent / image["path"]).resolve())
            elif isinstance(image, str) and image:
                b["content"]["image_source"] = str((source.parent / image).resolve())
    if len(result) != pages:
        say(f"  page count mismatch {len(result)} != {pages}: {pdf.name}")
        return None
    return result


def cut(src: pymupdf.Document, first: int, last: int, path: Path) -> Path:
    doc = pymupdf.open()
    doc.insert_pdf(src, from_page=first, to_page=last)
    doc.save(path)
    return path


def process(server: Server, work: Path, key: str, log: Path) -> None:
    pdf = work / "tables-pdf" / f"{key}.pdf"
    if not pdf.exists():
        pdf = work / "tables-pdf-held" / f"{key}.pdf"
    src = pymupdf.open(pdf)
    n = src.page_count
    expected = len(json.loads((work / "tables-pdf" / f"{key}.json").read_text()))
    assert n == expected, f"{key}: {n} pages vs {expected} table pages"
    tmp = work / "vlm-chunks" / key
    tmp.mkdir(parents=True, exist_ok=True)
    pages: list[list] = []
    failed: list[int] = []
    say(f"{key}: {n} pages")
    for first in range(0, n, CHUNK):
        last = min(first + CHUNK, n) - 1
        chunk = cut(src, first, last, tmp / f"{key}__p{first:04d}.pdf")
        result = read_chunk(server, chunk, tmp / f"out-{first:04d}", log)
        if result is None:
            server.restart()
            result = []
            for p in range(first, last + 1):
                one = cut(src, p, p, tmp / f"{key}__p{p:04d}-1.pdf")
                page = read_chunk(server, one, tmp / f"out-{p:04d}-1", log)
                if page is None:
                    server.restart()
                    failed.append(p + 1)
                    result.append([])
                else:
                    result.extend(page)
        pages.extend(result)
    dest = work / "vlm" / key / "vlm"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / f"{key}_content_list_v2.json").write_text(json.dumps(pages, ensure_ascii=False))
    say(f"{key}: done, {n - len(failed)}/{n} pages read, pipeline kept for {failed or 'none'}")


def main() -> None:
    staging, gpu, port, keys = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4:]
    log = staging / f"vlm-chunks-gpu{gpu}.mineru.log"
    server = Server(gpu, port, log)
    server.start()
    try:
        for key in keys:
            process(server, staging / "work", key, log)
    finally:
        server.stop()


if __name__ == "__main__":
    main()
