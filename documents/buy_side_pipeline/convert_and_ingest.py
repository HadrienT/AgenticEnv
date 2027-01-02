#!/usr/bin/env python3
"""Convert the PDFs of a manifest through MinerU and ingest them, in small batches.

`kbase ingest` alone starts MinerU once per PDF. Here one MinerU process takes a whole
batch, with the same options and adapter, and its Markdown goes to the cache `kbase ingest`
reads (documents/parsed/<sha256>.md); then the batch is ingested. The host also runs a
production site: one process at a time, one GPU, and every batch first checks the free
memory, disk and GPU memory. A PDF with active content is not parsed (oracles_pipeline/
secure.py).

    .venv/bin/python documents/buy_side_pipeline/convert_and_ingest.py \
        documents/manifest-quant-buy-side.yaml --work <dir> --gpu 1 [--size 8] [KEY ...]

Resumable: a PDF already in the cache is not converted again, and an unchanged document is
skipped by the ingestion.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import zoneinfo
from pathlib import Path
from typing import Any

import yaml
from corelib.config import get_settings
from corelib.hashing import sha256_file

REPO = Path(__file__).resolve().parents[2]
MINERU = Path.home() / "AgenticEnv" / ".mineru-venv" / "bin" / "mineru"
CACHE = REPO / "documents" / "parsed"
LOW_PRIORITY = ["nice", "-n", "15", "ionice", "-c3"]
MIN_DISK_GB, MIN_RAM_GB, MIN_RAM_RUNNING_GB, MIN_GPU_MB = 50, 14, 7, 11000
# Paper trading day: no heavy work.
QUIET = (dt.datetime(2027, 1, 4, 13, 0), dt.datetime(2027, 1, 4, 16, 15))


def load_secure() -> Any:
    path = REPO / "documents" / "oracles_pipeline" / "secure.py"
    spec = importlib.util.spec_from_file_location("secure", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def available_gb() -> float:
    lines = Path("/proc/meminfo").read_text().splitlines()
    return int(next(x for x in lines if x.startswith("MemAvailable")).split()[1]) / 2**20


def guard(gpu: str, needs_gpu: bool) -> None:
    now = dt.datetime.now(zoneinfo.ZoneInfo("Europe/Paris")).replace(tzinfo=None)
    ram, disk = available_gb(), shutil.disk_usage("/srv").free / 2**30
    used = ["nvidia-smi", "-i", gpu, "--query-gpu=memory.free", "--format=csv,noheader,nounits"]
    free = int(subprocess.run(used, capture_output=True, text=True, check=True).stdout)
    print(f"[{now:%H:%M:%S}] RAM {ram:.0f} GB, disk {disk:.0f} GB, GPU {gpu} {free} MB", flush=True)
    if disk < MIN_DISK_GB or ram < MIN_RAM_GB or QUIET[0] <= now <= QUIET[1]:
        sys.exit("STOP: too little memory or disk, or a quiet period")
    if needs_gpu and free < MIN_GPU_MB:
        sys.exit(f"STOP: GPU {gpu} is in use")


def run_mineru(inputs: Path, output: Path, gpu: str, log: Path) -> None:
    env = {
        **os.environ,
        "CUDA_VISIBLE_DEVICES": gpu,
        "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
        "MINERU_API_MAX_CONCURRENT_REQUESTS": "1",
        "TMPDIR": str(output.parent),  # /tmp is in memory on this host
    }
    command = [*LOW_PRIORITY, str(MINERU), "-p", str(inputs), "-o", str(output)]
    with log.open("w") as out:
        process = subprocess.Popen(
            [*command, "-b", "pipeline", "-m", "ocr"],
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        while process.poll() is None:
            time.sleep(2)
            if available_gb() < MIN_RAM_RUNNING_GB:
                os.killpg(process.pid, signal.SIGTERM)
                sys.exit("STOP: memory low during a conversion, MinerU stopped")


def convert(pdfs: dict[str, Path], work: Path, gpu: str) -> None:
    """Markdown of each PDF into the cache of `kbase ingest`."""
    shutil.rmtree(work, ignore_errors=True)
    inputs, output = work / "in", work / "out"
    inputs.mkdir(parents=True)
    output.mkdir()
    for key, pdf in pdfs.items():
        (inputs / f"{key}.pdf").symlink_to(pdf.resolve())
    run_mineru(inputs, output, gpu, work / "mineru.log")
    for key, pdf in pdfs.items():
        contents = sorted((output / key).rglob("*_content_list_v2.json"))
        if not contents:
            print(f"    NOT CONVERTED {key}", flush=True)
            continue
        cached = CACHE / f"{sha256_file(pdf)}.md"
        partial = cached.with_suffix(".partial")
        adapter = [sys.executable, str(REPO / "documents" / "mineru_adapter.py")]
        subprocess.run([*adapter, str(contents[0]), str(partial)], check=True, capture_output=True)
        partial.rename(cached)
    shutil.rmtree(output)  # page images, several MB per paper


def ingest(collection: str, documents: list[dict[str, Any]], target: Path) -> None:
    body = {"collection": collection, "documents": documents}
    target.write_text(yaml.safe_dump(body, allow_unicode=True, sort_keys=False))
    kbase = [*LOW_PRIORITY, str(REPO / ".venv" / "bin" / "kbase")]
    done = subprocess.run(
        [*kbase, "ingest", "--target", str(target)], capture_output=True, text=True, cwd=REPO
    )
    target.with_suffix(".log").write_text(done.stdout + "\n" + done.stderr)
    try:
        report = json.loads(done.stdout[: done.stdout.rindex("}") + 1])
    except ValueError:
        print(f"    INGEST FAILED {done.stdout[-300:]} {done.stderr[-300:]}", flush=True)
        return
    keys = ("documents_ingested", "documents_skipped", "chunks_written", "errors")
    print("    ", {k: report[k] for k in keys}, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("keys", nargs="*")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--gpu", default="1")
    parser.add_argument("--size", type=int, default=8)
    args = parser.parse_args()
    secure = load_secure()
    documents_dir = get_settings().paths.documents_dir
    manifest = yaml.safe_load(args.manifest.read_text())
    wanted = [d for d in manifest["documents"] if not args.keys or d["doc_key"] in args.keys]
    ready = []
    for document in wanted:
        path = documents_dir / document["path"]
        if not path.is_file():
            print(f"absent {document['doc_key']}", flush=True)
            continue
        verdict = secure.check(path) if path.suffix == ".pdf" else {"ok": True}
        if verdict["ok"]:
            ready.append((document, path))
        else:
            print(f"REFUSED {document['doc_key']}: {verdict['reason']}", flush=True)
    args.work.mkdir(parents=True, exist_ok=True)
    for start in range(0, len(ready), args.size):
        batch = ready[start : start + args.size]
        pdfs = {
            d["doc_key"]: p
            for d, p in batch
            if p.suffix == ".pdf" and not (CACHE / f"{sha256_file(p)}.md").is_file()
        }
        guard(args.gpu, bool(pdfs))
        print(f"batch {start // args.size}: {' '.join(d['doc_key'] for d, _ in batch)}", flush=True)
        if pdfs:
            convert(pdfs, args.work / "mineru", args.gpu)
        converted = [
            d for d, p in batch if p.suffix != ".pdf" or (CACHE / f"{sha256_file(p)}.md").is_file()
        ]
        if converted:
            name = f"{args.manifest.stem}-{dt.datetime.now():%m%d-%H%M%S}.yaml"
            ingest(manifest["collection"], converted, args.work / name)


if __name__ == "__main__":
    main()
