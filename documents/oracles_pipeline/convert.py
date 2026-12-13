"""PDF -> kbase Markdown with tables read twice.

1. `pipeline`: MinerU `pipeline` backend, forced OCR (as kbase's PdfParser) on every
   secured PDF: text, numbered equations, a first reading of the tables.
2. `tables`: the pages where (1) found a table are cut into a small PDF per document.
3. `vlm`: MinerU's VLM reads those pages again. It reads rotated, dense numeric tables
   cell by cell, where the pipeline packs or shifts rows.
4. `cross`: the pipeline reads the same pages rotated by 90 and 270 degrees, so a table
   printed sideways is upright in one of its readings.
5. `merge`: the VLM tables replace the pipeline ones in the document and publisher
   stamps are dropped. Every number of every VLM table (cells and notes) is checked
   against the pipeline's readings: cell by cell when one has the same table shape,
   otherwise among the numbers it read on that page. A number no reading confirms is a
   doubt, written to review/<doc_key>.json with its row, column, page and the crop of
   the table, for a human to settle.

Usage: python convert.py {pipeline,tables,vlm,cross,merge} <staging-dir> [--gpus 0,1]
Run with a venv holding pymupdf and pyyaml (`uv run --project ~/scihub-cli --with pyyaml`);
MinerU itself runs from AgenticEnv's .mineru-venv.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[2]
MINERU = Path.home() / "AgenticEnv" / ".mineru-venv" / "bin" / "mineru"

STAMP_RE = re.compile(
    r"^\s*(downloaded from|this content downloaded from|all use subject to|"
    r"electronic copy available at|copyright of .{0,80} is the property|"
    r"reproduced with permission|for personal use only)",
    re.IGNORECASE,
)
NUM_RE = re.compile(r"(?<![\w.])[-−–]?\d+(?:[.,]\d+)*(?:\*+)?")


def adapter() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "mineru_adapter", REPO / "documents" / "mineru_adapter.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def secured_pdfs(staging: Path) -> list[Path]:
    report = staging / "secure-report.jsonl"
    # The last row per file wins: a scrubbed copy is checked again after its first FAIL.
    verdict = {row["file"]: row["ok"] for row in map(json.loads, report.read_text().splitlines())}
    return sorted(p for p in (staging / "pdf").glob("*.pdf") if verdict.get(p.name))


def content_list(root: Path, key: str) -> Path | None:
    found = sorted(root.glob(f"{key}/*/{key}_content_list_v2.json"))
    return found[0] if found else None


# --- running MinerU -------------------------------------------------------------------


def run_mineru(
    inputs: list[Path],
    work: Path,
    name: str,
    backend: list[str],
    gpus: list[str],
    extra_env: dict[str, str] | None = None,
):
    """Shard `inputs` over the GPUs (one MinerU process each, inputs as symlinks)."""
    if not inputs:
        print(f"{name}: nothing to do")
        return
    shards = [inputs[i :: len(gpus)] for i in range(len(gpus))]
    procs = []
    for gpu, shard in zip(gpus, shards, strict=False):
        if not shard:
            continue
        in_dir = work / f"{name}-in" / f"gpu{gpu}"
        shutil.rmtree(in_dir, ignore_errors=True)
        in_dir.mkdir(parents=True)
        for pdf in shard:
            (in_dir / pdf.name).symlink_to(pdf.resolve())
        log = (work / f"{name}-gpu{gpu}.log").open("w")
        env = {
            **os.environ,
            "CUDA_VISIBLE_DEVICES": gpu,
            "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
            **(extra_env or {}),
        }
        cmd = [str(MINERU), "-p", str(in_dir), "-o", str(work / name), *backend]
        print(f"{name}: GPU {gpu}, {len(shard)} files")
        procs.append((subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT), log))
    for proc, log in procs:
        proc.wait()
        log.close()
        print(f"{name}: process exited {proc.returncode} ({log.name})")


def cmd_pipeline(staging: Path, gpus: list[str]) -> None:
    work = staging / "work"
    todo = [p for p in secured_pdfs(staging) if not content_list(work / "pipeline", p.stem)]
    # One request at a time: in parallel, each batch takes about 4 GB on top of the
    # server's 10 GB, enough for CUDA OOM on a 16 GB card shared with another service.
    run_mineru(
        todo,
        work,
        "pipeline",
        ["-b", "pipeline", "-m", "ocr"],
        gpus,
        extra_env={"MINERU_API_MAX_CONCURRENT_REQUESTS": "1"},
    )


def cmd_tables(staging: Path) -> None:
    import pymupdf

    work = staging / "work"
    out_dir = work / "tables-pdf"
    out_dir.mkdir(parents=True, exist_ok=True)
    for pdf in secured_pdfs(staging):
        key = pdf.stem
        source = content_list(work / "pipeline", key)
        if source is None or (out_dir / f"{key}.json").exists():
            continue
        pages = json.loads(source.read_text())
        table_pages = [
            i for i, blocks in enumerate(pages) if any(b["type"] == "table" for b in blocks)
        ]
        (out_dir / f"{key}.json").write_text(json.dumps(table_pages))
        if not table_pages:
            continue
        src = pymupdf.open(pdf)
        sub = pymupdf.open()
        for i in table_pages:
            sub.insert_pdf(src, from_page=i, to_page=i)
        sub.save(out_dir / f"{key}.pdf")
        rot_dir = work / "tables-rot"
        rot_dir.mkdir(exist_ok=True)
        for angle in (90, 270):
            rotated = pymupdf.open(out_dir / f"{key}.pdf")
            for page in rotated:
                page.set_rotation((page.rotation + angle) % 360)
            rotated.save(rot_dir / f"{key}__r{angle}.pdf")
        print(f"{key}: {len(table_pages)} table pages")


def cmd_vlm(staging: Path, gpus: list[str]) -> None:
    work = staging / "work"
    todo = [
        p
        for p in sorted((work / "tables-pdf").glob("*.pdf"))
        if not content_list(work / "vlm", p.stem)
    ]
    # The transformers VLM keeps generation state (Qwen2-VL rope deltas) on the model
    # object: concurrent requests in one server corrupt each other's batches
    # ("expanded size of the tensor ... must match"), so one request at a time.
    run_mineru(
        todo,
        work,
        "vlm",
        ["-b", "vlm-engine"],
        gpus,
        extra_env={"MINERU_API_MAX_CONCURRENT_REQUESTS": "1"},
    )


def cmd_cross(staging: Path, gpus: list[str]) -> None:
    work = staging / "work"
    todo = [
        p
        for p in sorted((work / "tables-rot").glob("*.pdf"))
        if not content_list(work / "pipeline-rot", p.stem)
    ]
    run_mineru(todo, work, "pipeline-rot", ["-b", "pipeline", "-m", "ocr"], gpus)


# --- merge and cross-check ------------------------------------------------------------


class _Cells(HTMLParser):
    """Raw cells with spans, to locate each number by row and column."""

    def __init__(self) -> None:
        super().__init__()
        self.raw: list[list[tuple[str, int, int]]] = []
        self._row: list[tuple[str, int, int]] | None = None
        self._cell: list[str] | None = None
        self._span = (1, 1)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            values = dict(attrs)
            self._cell = []
            self._span = (int(values.get("rowspan") or 1), int(values.get("colspan") or 1))

    def handle_endtag(self, tag: str) -> None:
        if tag == "tr" and self._row is not None:
            self.raw.append(self._row)
            self._row = None
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append((" ".join("".join(self._cell).split()), *self._span))
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def table_cells(html: str) -> tuple[list[dict], dict[tuple[int, int], str]]:
    """Each raw cell once (with its top-left position), and the expanded grid."""
    parser = _Cells()
    parser.feed(html)
    grid: dict[tuple[int, int], str] = {}
    cells = []
    for r, row in enumerate(parser.raw):
        c = 0
        for text, rowspan, colspan in row:
            while (r, c) in grid:
                c += 1
            for dr in range(rowspan):
                for dc in range(colspan):
                    grid.setdefault((r + dr, c + dc), text)
            cells.append({"row": r, "col": c, "text": text})
            c += colspan
    return cells, grid


def numbers(text: str) -> list[str]:
    text = text.replace("−", "-").replace("–", "-")
    return [n for n in NUM_RE.findall(text)]


def block_text(block: dict, render_runs) -> str:
    content = block.get("content", {})
    parts = []
    for key, value in content.items():
        if key == "html":
            parts.append(re.sub(r"<[^>]+>", " ", value))
        elif isinstance(value, list) and value and isinstance(value[0], dict):
            if "item_content" in value[0]:
                parts.extend(render_runs(item.get("item_content", [])) for item in value)
            else:
                parts.append(render_runs(value))
        elif key == "math_content":
            parts.append(value)
    return " ".join(parts)


def is_stamp(block: dict, render_runs) -> bool:
    if block["type"] not in (
        "page_aside_text",
        "page_footer",
        "page_header",
        "paragraph",
        "page_footnote",
    ):
        return False
    return bool(STAMP_RE.match(block_text(block, render_runs)))


def edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _plain(token: str) -> str:
    return token.rstrip("*")


def _cell_numbers(grid: dict[tuple[int, int], str]) -> dict[tuple[int, int], list[str]]:
    return {pos: numbers(text) for pos, text in grid.items() if numbers(text)}


def check_table(block: dict, readings: list[list[dict]], render_runs) -> dict:
    """Confirm each number of a VLM table with the pipeline's readings of the same page.

    `readings`: the page's blocks as the pipeline read it upright, rotated 90 and 270.
    When one reading holds a table of the same shape, cells are compared position by
    position; otherwise a number is confirmed if some reading saw it on the page."""
    content = block["content"]
    cells, grid = table_cells(content.get("html", ""))
    shape = (1 + max((r for r, _ in grid), default=-1), 1 + max((c for _, c in grid), default=-1))
    header = {c: grid.get((0, c), "") for _, c in grid}
    mine = _cell_numbers(grid)

    best, best_score = None, 0.0
    for blocks in readings:
        for other in blocks:
            if other["type"] != "table":
                continue
            _, other_grid = table_cells(other["content"].get("html", ""))
            other_shape = (
                1 + max((r for r, _ in other_grid), default=-1),
                1 + max((c for _, c in other_grid), default=-1),
            )
            if other_shape != shape or not mine:
                continue
            theirs = _cell_numbers(other_grid)
            score = sum(
                [_plain(t) for t in theirs.get(pos, [])] == [_plain(t) for t in toks]
                for pos, toks in mine.items()
            ) / len(mine)
            if score > best_score:
                best, best_score = theirs, score

    pools = [
        Counter(tok for b in blocks for tok in numbers(block_text(b, render_runs)))
        for blocks in readings
    ]
    pool: Counter = Counter()
    for counter in pools:
        for tok, n in counter.items():
            pool[tok] = max(pool[tok], n)

    def take(token: str) -> str:
        if pool[token] > 0:
            pool[token] -= 1
            return "exact"
        for candidate in pool:
            if _plain(candidate) == _plain(token) and pool[candidate] > 0:
                pool[candidate] -= 1
                return "star"
        return "none"

    doubts, star_mismatch, agreed, total = [], [], 0, 0
    cellwise = best is not None and best_score >= 0.8

    def record(row, col, text, token, other, kind):
        where = {
            "row": row,
            "col": col,
            "row_label": " / ".join(grid.get((row, c), "") for c in range(2))
            if isinstance(row, int)
            else "table notes",
            "column": header.get(col, "") if col is not None else "",
            "cell": text,
            "vlm": token,
            "pipeline": other,
        }
        (star_mismatch if kind == "star" else doubts).append(where)

    for cell in cells:
        pos = (cell["row"], cell["col"])
        toks = numbers(cell["text"])
        if not toks:
            continue
        if cellwise:
            theirs = best.get(pos, [])
            for i, token in enumerate(toks):
                total += 1
                other = theirs[i] if i < len(theirs) else None
                if other == token:
                    agreed += 1
                elif other is not None and _plain(other) == _plain(token):
                    agreed += 1
                    record(*pos, cell["text"], token, other, "star")
                else:
                    record(*pos, cell["text"], token, other, "doubt")
        else:
            for token in toks:
                total += 1
                outcome = take(token)
                if outcome == "none":
                    near = sorted(
                        (
                            t
                            for t, n in pool.items()
                            if n > 0 and edit_distance(_plain(t), _plain(token)) <= 2
                        ),
                        key=lambda t: edit_distance(t, token),
                    )[:3]
                    record(*pos, cell["text"], token, near, "doubt")
                else:
                    agreed += 1
                    if outcome == "star":
                        record(*pos, cell["text"], token, None, "star")
    notes = render_runs(content.get("table_footnote", []))
    for token in numbers(notes):
        total += 1
        if take(token) == "none":
            record("notes", None, notes, token, None, "doubt")
        else:
            agreed += 1
    image = content.get("image_source")
    return {
        "caption": render_runs(content.get("table_caption", [])),
        "mode": f"cell-by-cell ({best_score:.0%} of cells equal)" if cellwise else "page numbers",
        "numbers": total,
        "agreed": agreed,
        "doubts": doubts,
        "asterisk_mismatch": star_mismatch,
        "rows": shape[0],
        "cols": shape[1],
        "image": image.get("path") if isinstance(image, dict) else image,
    }


def identity(pages: list, title: str, render_runs) -> float:
    words = {w for w in re.findall(r"[a-z]{4,}", title.lower())}
    if not words:
        return 1.0
    text = " ".join(block_text(b, render_runs) for p in pages[:3] for b in p).lower()
    return round(sum(w in text for w in words) / len(words), 2)


def cmd_merge(staging: Path, manifest: Path) -> None:
    import yaml

    mod = adapter()
    render_runs = mod.render_runs
    titles = {d["doc_key"]: d["title"] for d in yaml.safe_load(manifest.read_text())["documents"]}
    work = staging / "work"
    md_dir, review_dir, merged_dir = staging / "md", staging / "review", work / "merged"
    for d in (md_dir, review_dir, merged_dir):
        d.mkdir(parents=True, exist_ok=True)
    summary = []
    for pdf in secured_pdfs(staging):
        key = pdf.stem
        source = content_list(work / "pipeline", key)
        if source is None:
            summary.append({"doc_key": key, "status": "no pipeline output"})
            continue
        pages = json.loads(source.read_text())
        table_pages = json.loads((work / "tables-pdf" / f"{key}.json").read_text())
        vlm_by_page: dict[int, list[dict]] = {}
        rot_pages: dict[int, list] = {}
        for angle in (90, 270):
            rot_source = content_list(work / "pipeline-rot", f"{key}__r{angle}")
            if rot_source is not None:
                rot_pages[angle] = json.loads(rot_source.read_text())
        vlm_source = content_list(work / "vlm", key) if table_pages else None
        if vlm_source is not None:
            image_root = vlm_source.parent
            for sub_index, blocks in enumerate(json.loads(vlm_source.read_text())):
                tables = [b for b in blocks if b["type"] == "table"]
                for t in tables:
                    image = t["content"].get("image_source")
                    path = image.get("path") if isinstance(image, dict) else image
                    if path:
                        t["content"]["_image_abs"] = str(image_root / path)
                vlm_by_page[table_pages[sub_index]] = tables
        review = {
            "doc_key": key,
            "title": titles.get(key, ""),
            "title_match": identity(pages, titles.get(key, ""), render_runs),
            "pages": len(pages),
            "tables": [],
        }
        merged = []
        for page_index, blocks in enumerate(pages):
            kept = [b for b in blocks if not is_stamp(b, render_runs)]
            vlm_tables = vlm_by_page.get(page_index, [])
            readings = [blocks]
            if page_index in table_pages:
                sub_index = table_pages.index(page_index)
                for angle in (90, 270):
                    rot = rot_pages.get(angle)
                    if rot is not None and sub_index < len(rot):
                        readings.append(rot[sub_index])
            if page_index in table_pages and not vlm_tables:
                for b in kept:
                    if b["type"] == "table":
                        review["tables"].append(
                            {
                                "page": page_index + 1,
                                "status": "VLM found no table; pipeline reading kept",
                                "caption": render_runs(b["content"].get("table_caption", [])),
                            }
                        )
            new_page, inserted = [], False
            for b in kept:
                if b["type"] == "table" and vlm_tables:
                    if not inserted:
                        new_page.extend(vlm_tables)
                        inserted = True
                    continue
                new_page.append(b)
            if vlm_tables and not inserted:
                new_page.extend(vlm_tables)
            for t in vlm_tables:
                result = check_table(t, readings, render_runs)
                result["page"] = page_index + 1
                result["image"] = t["content"].get("_image_abs")
                result["status"] = "checked"
                review["tables"].append(result)
            merged.append(new_page)
        merged_path = merged_dir / f"{key}.json"
        merged_path.write_text(json.dumps(merged, ensure_ascii=False))
        warnings = mod.convert(merged_path, md_dir / f"{key}.md")
        review["adapter_warnings"] = warnings
        (review_dir / f"{key}.json").write_text(json.dumps(review, ensure_ascii=False, indent=1))
        checked = [t for t in review["tables"] if t.get("status") == "checked"]
        summary.append(
            {
                "doc_key": key,
                "status": "converted",
                "pages": len(pages),
                "title_match": review["title_match"],
                "tables": len(review["tables"]),
                "numbers": sum(t["numbers"] for t in checked),
                "doubts": sum(len(t["doubts"]) for t in checked),
                "asterisk_mismatch": sum(len(t["asterisk_mismatch"]) for t in checked),
                "unchecked_tables": len(review["tables"]) - len(checked),
            }
        )
        print(json.dumps(summary[-1]))
    (staging / "convert-summary.json").write_text(json.dumps(summary, indent=1))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("step", choices=["pipeline", "tables", "vlm", "cross", "merge"])
    parser.add_argument("staging", type=Path)
    parser.add_argument("--gpus", default="0,1")
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    gpus = args.gpus.split(",")
    if args.step == "pipeline":
        cmd_pipeline(args.staging, gpus)
    elif args.step == "tables":
        cmd_tables(args.staging)
    elif args.step == "vlm":
        cmd_vlm(args.staging, gpus)
    elif args.step == "cross":
        cmd_cross(args.staging, gpus)
    else:
        cmd_merge(args.staging, args.manifest)


if __name__ == "__main__":
    sys.exit(main())
