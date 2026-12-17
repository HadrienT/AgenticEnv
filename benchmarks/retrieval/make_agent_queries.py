"""Builds `queries-agents.yaml`: reference queries taken from what agents really searched.

The queries are the unscoped `kb.search` calls of the MCP server's log
(`obs.tool_invocations`, the source of `kbase usage`); searches restricted to named
documents (`doc_keys`) are left out, they test a lookup, not retrieval. Relevance is
judged on a pool, TREC-style, so the labels do not favour the configuration in
production:

    pool   for each query, the union of the top chunks of several configurations
           (hybrid with and without the reranker, vector only, lexical only), shuffled,
           with no trace of which configuration returned what;
    judge  every pooled chunk graded 0-3 on the UMBRELA scale (arXiv 2406.06519) by an
           LLM that is *not* our reranker: a judge that ranks the same way as the
           system it scores is circular (arXiv 2601.04455, 2510.04633);
    build  documents with a chunk graded >= 2 become `expected`, the leaf section titles
           of those chunks `expected_sections`. A query with no such chunk goes to
           `queries-agents-gaps.yaml`: the corpus does not answer it.

    uv run python benchmarks/retrieval/make_agent_queries.py pool --out <pool.json>
    uv run python benchmarks/retrieval/make_agent_queries.py build --pool <pool.json> \
        --judgments <dir of judgment files>

`judgments-agents.json` keeps every grade by document and section path (stable across
re-ingestion, unlike chunk ids), so a configuration that surfaces unjudged passages can
be judged incrementally rather than counted as a miss. Chunk text is not versioned.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any

import yaml
from corelib.config import repo_root
from corelib.db import session_scope
from kbase.config import load_kbase_config
from kbase.retrieval.factory import build_retriever
from kbase.retrieval.query import RetrievalFilters, RetrievalQuery

from kbase import usage

SEED = 20261213
# (name, strategy, rerank, depth): what each configuration contributes to the pool.
SYSTEMS = (
    ("hybrid-rerank", "hybrid", True, 10),
    ("hybrid-raw", "hybrid", False, 10),
    ("vector", "vector", False, 5),
    ("lexical", "lexical", False, 5),
)
CONTENT_CHARS = 1200
RELEVANT = 2

OUT_DIR = Path("benchmarks/retrieval")
QUERIES_FILE = OUT_DIR / "queries-agents.yaml"
GAPS_FILE = OUT_DIR / "queries-agents-gaps.yaml"
JUDGMENTS_FILE = OUT_DIR / "judgments-agents.json"


def logged_queries() -> list[dict[str, Any]]:
    """Unique unscoped searches, first occurrence kept, oldest first."""
    with session_scope() as session:
        calls = usage.load_server_calls(session)
    seen: dict[str, dict[str, Any]] = {}
    for call in calls:
        args = call.args
        text = str(args.get("text") or "").strip()
        if call.tool != "kb.search" or not text or args.get("doc_keys"):
            continue
        seen.setdefault(
            text,
            {
                "text": text,
                "collections": args.get("collections"),
                "jurisdictions": args.get("jurisdictions"),
                "ts": call.ts.isoformat(),
            },
        )
    return list(seen.values())


def pool(out: Path) -> None:
    retriever = build_retriever(load_kbase_config())
    rng = random.Random(SEED)
    rows = []
    for qid, query in enumerate(logged_queries(), start=1):
        filters = RetrievalFilters(
            collections=query["collections"], jurisdictions=query["jurisdictions"]
        )
        candidates: dict[str, dict[str, Any]] = {}
        for name, strategy, rerank, depth in SYSTEMS:
            result = retriever.retrieve(
                RetrievalQuery(
                    text=query["text"], k=depth, filters=filters, strategy=strategy, rerank=rerank
                )
            )
            # `retrieve()` falls back to the fused order when the reranker is down: that
            # run would be a copy of `hybrid-raw` under another name (it happened on
            # 2026-12-13: the first pool has no reranked run).
            if rerank and any("reranker unavailable" in w for w in result.warnings):
                raise SystemExit(f"reranker unavailable, not pooling {name}: {result.warnings}")
            for chunk in result.chunks:
                entry = candidates.setdefault(
                    chunk.chunk.chunk_id,
                    {
                        "chunk_id": chunk.chunk.chunk_id,
                        "doc_key": chunk.citation.doc_key,
                        "document": chunk.citation.document,
                        "section_path": chunk.citation.section_path,
                        "content": chunk.chunk.content[:CONTENT_CHARS],
                        "systems": {},
                    },
                )
                entry["systems"][name] = chunk.rank
        pooled = list(candidates.values())
        rng.shuffle(pooled)
        rows.append({"qid": f"a{qid:03d}", **query, "pool": pooled})
        print(f"a{qid:03d} {len(pooled):3d} candidates  {query['text'][:70]}", file=sys.stderr)
    out.write_text(json.dumps(rows, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def _leaf(section_path: str | None) -> str | None:
    if not section_path:
        return None
    leaf = section_path.split("›")[-1].strip()
    # Drop the leading number: the eval matches titles inside the section path.
    head, _, rest = leaf.partition(" ")
    return rest.strip() if rest and head.rstrip(".").replace(".", "").isdigit() else leaf


def build(pool_path: Path, judgments_dir: Path) -> None:
    rows = json.loads(pool_path.read_text(encoding="utf-8"))
    grades: dict[str, dict[str, int]] = {}
    for path in sorted(judgments_dir.glob("*.json")):
        for qid, by_chunk in json.loads(path.read_text(encoding="utf-8")).items():
            grades.setdefault(qid, {}).update({k: int(v) for k, v in by_chunk.items()})
    root = repo_root()
    queries, gaps, judgments = [], [], []
    for row in rows:
        graded = grades.get(row["qid"])
        if graded is None or len(graded) < len(row["pool"]):
            raise SystemExit(f"{row['qid']}: {len(graded or {})}/{len(row['pool'])} judged")
        expected: list[str] = []
        sections: list[str] = []
        for cand in sorted(row["pool"], key=lambda c: -graded[c["chunk_id"]]):
            grade = graded[cand["chunk_id"]]
            judgments.append(
                {
                    "qid": row["qid"],
                    "doc_key": cand["doc_key"],
                    "section_path": cand["section_path"],
                    "grade": grade,
                    "systems": cand["systems"],
                }
            )
            if grade >= RELEVANT:
                if cand["doc_key"] not in expected:
                    expected.append(cand["doc_key"])
                leaf = _leaf(cand["section_path"])
                if leaf and leaf not in sections:
                    sections.append(leaf)
        entry: dict[str, Any] = {"category": "agent", "text": row["text"], "expected": expected}
        if sections:
            entry["expected_sections"] = sections
        if row["collections"]:
            entry["collections"] = row["collections"]
        if row["jurisdictions"]:
            entry["jurisdictions"] = row["jurisdictions"]
        (queries if expected else gaps).append(entry)
    header = (
        "# Generated by make_agent_queries.py from the kbase MCP log (real agent searches),\n"
        "# judged on a pooled set of candidates (see the script). Do not edit by hand:\n"
        "# rejudge and rebuild.\n"
    )
    for path, items in ((QUERIES_FILE, queries), (GAPS_FILE, gaps)):
        body = yaml.safe_dump({"queries": items}, allow_unicode=True, sort_keys=False, width=100)
        (root / path).write_text(header + body, encoding="utf-8")
    (root / JUDGMENTS_FILE).write_text(
        json.dumps(judgments, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"{len(queries)} queries, {len(gaps)} gaps, {len(judgments)} judgments")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pool")
    p.add_argument("--out", type=Path, required=True)
    b = sub.add_parser("build")
    b.add_argument("--pool", type=Path, required=True)
    b.add_argument("--judgments", type=Path, required=True)
    args = parser.parse_args()
    if args.cmd == "pool":
        pool(args.out)
    else:
        build(args.pool, args.judgments)


if __name__ == "__main__":
    main()
