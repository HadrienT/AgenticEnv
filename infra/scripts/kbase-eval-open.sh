#!/usr/bin/env bash
# The measurements of search still open for issue #85, in one run: every variant below
# against the production configuration, on every reference set, then one table.
#
#   AGX_DB_NAME=agenticenv_eval bash infra/scripts/kbase-eval-open.sh [output directory]
#
# Runs on the copy of the base only (docs/runbook.md, "Measuring search"): it refuses any
# other database name, and asks the server which database it is connected to. The searches
# are logged in the copy. It uses the running embedding and reranking servers and starts or
# stops none: `kbase eval` fails when one is down, and the run stops there. It changes no
# configuration: the variants are copies of configs/kbase.yaml in the output directory
# (default: $AGX_PATHS_DOCUMENTS_DIR/logs/eval-85-<date>), beside the JSON reports.
#
# Variants (issue #128, "The fusion loses passages": passages one branch ranks in its first
# five do not reach the fused top 10):
#   rrf-10, rrf-30  a smaller rrf_k gives more weight to the first ranks of one branch
#   pool-200        the cross-encoder reads every fused candidate, not the first 100; not run
#                   on the regulation sets, whose pool of 50 was measured on 2026-11-26
# Not here: what needs another model server, a re-ingestion or the main LLM (issue #85).
set -euo pipefail

COPY=agenticenv_eval
if [ "${AGX_DB_NAME:-}" != "$COPY" ]; then
  echo "refusing to run: AGX_DB_NAME is '${AGX_DB_NAME:-}', not '$COPY' (the copy, never the production base)" >&2
  exit 2
fi
export AGX_DB_NAME   # wins over .env, which names the production base
unset AGX_KBASE_CONFIG AGX_CONFIGS_DIR VIRTUAL_ENV

out="${1:+$(realpath -m "$1")}"
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

# The database really reached, and what it holds; also the default output directory.
default_out="$(uv run python - "$COPY" <<'PY'
import sys
from datetime import datetime

from corelib.config import get_settings
from corelib.db import pending_migrations, session_scope
from corelib.errors import ConfigError
from kbase.config import load_kbase_config
from kbase.ingestion.writer import assert_model_matches
from sqlalchemy import text

again = "make the copy again: bash infra/scripts/kbase-eval-copy.sh --replace"

with session_scope() as session:
    name, chunks = session.execute(
        text("SELECT current_database(), (SELECT count(*) FROM kb.chunks)")
    ).one()
    # An old copy fails in the middle of a search, or measures vectors nobody uses any more.
    if name == sys.argv[1] and (pending := pending_migrations(session)):
        sys.exit(f"refusing to run: {name} lacks {', '.join(pending)}; {again}")
    model = load_kbase_config().embeddings
    try:
        assert_model_matches(session, model.model_name, model.model_version)
    except ConfigError as exc:
        sys.exit(f"refusing to run: {exc.message}; {again}")
if name != sys.argv[1] or not chunks:
    sys.exit(f"refusing to run: connected to {name!r}, {chunks} chunks")
print(f"database {name}: {chunks} chunks", file=sys.stderr)
print(get_settings().paths.documents_dir / "logs" / f"eval-85-{datetime.now():%Y-%m-%dT%H%M}")
PY
)"
out="${out:-$default_out}"
if [ -n "$(ls -A "$out" 2>/dev/null)" ]; then
  echo "refusing to run: $out is not empty" >&2
  exit 2
fi
mkdir -p "$out/configs"

uv run python - "$out/configs" <<'PY'
import copy
import sys
from pathlib import Path

import yaml

base = yaml.safe_load(Path("configs/kbase.yaml").read_text(encoding="utf-8"))
variants = {"baseline": base}
for rrf_k in (10, 30):
    variants[f"rrf-{rrf_k}"] = copy.deepcopy(base)
    variants[f"rrf-{rrf_k}"]["retrieval"]["rrf_k"] = rrf_k
variants["pool-200"] = copy.deepcopy(base)
variants["pool-200"]["retrieval"]["rerank"]["candidates"] = 200
for name, config in variants.items():
    path = Path(sys.argv[1]) / f"{name}.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
PY

measure() {  # variant, reference set, then the arguments of `kbase eval`
  local variant="$1" refs="$2"
  shift 2
  echo "=== $(date -Is) $variant $refs" >&2
  AGX_CONFIGS_DIR="$out/configs" AGX_KBASE_CONFIG="$variant.yaml" uv run kbase eval "$@" \
    --label "$variant $refs" --details --output "$out/$variant.$refs.json" >"$out/last-eval.log" \
    || { cat "$out/last-eval.log" >&2; echo "stopped at $variant $refs" >&2; exit 1; }
}
sets=benchmarks/retrieval
for variant in baseline rrf-10 rrf-30 pool-200; do
  measure "$variant" general --queries $sets/queries.yaml --collection quant
  measure "$variant" sections --queries $sets/queries-sections.yaml --collection quant
  measure "$variant" agents --queries $sets/queries-agents.yaml
  [ "$variant" = pool-200 ] && continue
  measure "$variant" basel --queries $sets/queries-regulation.yaml --jurisdiction intl
  measure "$variant" jurisdictions --queries $sets/queries-jurisdictions.yaml
done
rm -f "$out/last-eval.log"

# Prompt-injection patterns over the real corpus: what the allowlist still lacks.
uv run kbase verify >"$out/verify.json" || echo "kbase verify reports defects: $out/verify.json" >&2

uv run python - "$out" <<'PY' | tee "$out/table.txt"
import json
import sys
from collections import defaultdict
from pathlib import Path

import yaml

out, sets = Path(sys.argv[1]), Path("benchmarks/retrieval")
SETS = ("general", "sections", "agents", "basel", "jurisdictions")
VARIANTS = ("baseline", "rrf-10", "rrf-30", "pool-200")

# Documents judged for each agent query: an unjudged one counts as a miss, so a variant that
# brings many cannot be compared before they are judged (issue #128, "Pooling bias"). The
# judgments carry query numbers: those with a relevant passage are the queries, in order.
judged, relevant = defaultdict(set), defaultdict(set)
for row in json.loads((sets / "judgments-agents.json").read_text(encoding="utf-8")):
    judged[row["qid"]].add(row["doc_key"])
    if row["grade"] >= 2:
        relevant[row["qid"]].add(row["doc_key"])
queries = yaml.safe_load((sets / "queries-agents.yaml").read_text(encoding="utf-8"))["queries"]
qids = sorted(relevant)
if len(queries) != len(qids) or any(
    not relevant[qid] <= set(q["expected"]) for q, qid in zip(queries, qids)
):
    sys.exit("judgments-agents.json and queries-agents.yaml do not match: rebuild them")
# Four expected documents have no relevant grade in the judgments: judged all the same.
judged_docs = {q["text"]: judged[qid] | set(q["expected"]) for q, qid in zip(queries, qids)}


def number(value: float | None) -> str:
    return "     -" if value is None else f"{value:6.3f}"


def hits(report: dict) -> list[bool]:
    """Found in the first 10: the passage where the set names passages, else the document."""
    key = "section_hit_rank" if report["overall"]["section_queries"] else "hit_rank"
    return [d[key] is not None and d[key] <= 10 for d in report["details"]]


print(f"{'set':14}{'variant':10}   R@5   R@10    MRR   nDCG  pR@5  pR@10   pMRR  p50 ms  +/-@10 unjudged")
for name in SETS:
    baseline = json.loads((out / f"baseline.{name}.json").read_text(encoding="utf-8"))
    for variant in VARIANTS:
        path = out / f"{variant}.{name}.json"
        if not path.is_file():
            continue
        report = json.loads(path.read_text(encoding="utf-8"))
        m = report["overall"]
        pairs = list(zip(hits(baseline), hits(report), strict=True))
        gained, lost = pairs.count((False, True)), pairs.count((True, False))
        unjudged = ""
        if name == "agents":
            tops = [(d["text"], doc) for d in report["details"] for doc in d["top_documents"]]
            unjudged = f"{sum(doc not in judged_docs[q] for q, doc in tops)}/{len(tops)}"
        keys = ("recall_at_5", "recall_at_10", "mrr", "ndcg_at_10")
        keys += ("section_recall_at_5", "section_recall_at_10", "section_mrr")
        cells = " ".join(number(m[k]) for k in keys)
        change = f"+{gained}/-{lost}"
        print(f"{name:14}{variant:10}{cells} {m['latency_p50_ms']:7.0f} {change:>7} {unjudged:>8}")
suspects = json.loads((out / "verify.json").read_text(encoding="utf-8"))["injection_suspects"]
print("\npR, pMRR: passages. +/-@10: queries gained and lost at 10 against the baseline.")
print("unjudged: documents of the top 5 nobody graded. A variant with more of them than the")
print("baseline must be pooled and judged before its scores are compared (issue #128).")
print("p50: the baseline runs first, on a cold cache: a gap of 0.1 s means nothing.")
print(f"prompt-injection suspects: {len(suspects)} (verify.json)")
print(f"reports: {out}")
PY
