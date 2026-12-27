#!/usr/bin/env bash
# WP21 monthly refresh of the regulation collection: fetch every source again (Basel
# Framework, EU Cellar, PRA Rulebook, eCFR, legislation.gov.uk, Federal Register, PDFs),
# read new formula images through MinerU, re-ingest what changed (ingestion skips a
# document whose file is unchanged, by sha256), check, evaluate, and comment the result
# on issue #71. Runs from the deployed checkout. Scheduled by Airflow in ~/data-ingest
# (DAG `kbase_regulation_refresh`), which reaches the host over SSH with a key whose
# forced command is this script (infra/scripts/install-refresh-access.sh); the summary
# goes to standard output, so it shows in the Airflow task log.
#
#   bash ~/AgenticEnv/infra/scripts/kbase-regulation-refresh.sh   # run it by hand
#
# Network: polite fetching (3 s between requests, generic user agent), a few hundred
# requests in all. GPU: MinerU on new formula images and Basel chapter PDFs only.
set -uo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
set -a; . ./.env; set +a
export CUDA_VISIBLE_DEVICES="${KBASE_MINERU_GPU:-1}"   # MinerU only; kbase itself uses no GPU
unset VIRTUAL_ENV

stamp="$(date +%Y-%m-%dT%H%M)"
logs="$AGX_PATHS_DOCUMENTS_DIR/logs"
mkdir -p "$logs"
log="$logs/regulation-refresh-$stamp.log"
exec 3>&1            # the caller's output (Airflow's SSH task): the summary goes there
exec >>"$log" 2>&1

status=0
step() {
  echo "=== $(date -Is) $*"
  if ! "$@"; then
    echo "!!! failed: $*"
    status=1
  fi
}
ingested() {  # documents re-ingested by one manifest (the others were unchanged)
  local manifest="$1" out
  echo "=== $(date -Is) ingest $manifest"
  if ! out="$(uv run kbase ingest --target "$manifest")"; then
    echo "$out"; echo "!!! failed: ingest $manifest"; status=1; return
  fi
  echo "$out"
  printf '%s' "$out" | uv run python -c \
    'import json,sys; t=sys.stdin.read(); d=json.loads(t[t.find("{"):]); print(d["documents_ingested"])' \
    > "$logs/.refresh-$stamp-$(basename "$manifest" .yaml)"
}

# Sources. Basel: every standard of the manifest, then its formulas (MinerU on the
# chapter PDFs, cached by content hash).
basel_args=()
for std in BCP CAP CRE DIS LCR LEV LEX MAR MGN NSF OPE RBC SCO SRP; do basel_args+=(--standard "$std"); done
step uv run kbase harvest-basel "${basel_args[@]}"
step uv run kbase basel-formulas
for catalog in configs/harvest/regulation-wave*.yaml; do
  step uv run kbase harvest-regulation --catalog "$catalog"
done
step uv run kbase regulation-formulas

for manifest in documents/manifest-regulation.yaml documents/manifest-regulation-guidance.yaml \
                documents/manifest-regulation-{intl,eu,uk,us}.yaml; do
  [ -f "$manifest" ] && ingested "$manifest"
done
verify_base() { uv run kbase verify | tee "$logs/verify-$stamp.json"; }
step verify_base
step uv run kbase eval --queries benchmarks/retrieval/queries-jurisdictions.yaml \
  --label "refresh-$stamp-jurisdictions" --details --output "$logs/eval-$stamp-jurisdictions.json"
step uv run kbase eval --queries benchmarks/retrieval/queries-regulation.yaml --jurisdiction intl \
  --label "refresh-$stamp-basel" --output "$logs/eval-$stamp-basel.json"
step uv run kbase eval --queries benchmarks/retrieval/queries.yaml --collection quant \
  --label "refresh-$stamp-quant" --output "$logs/eval-$stamp-quant.json"

summary="$(uv run python - "$logs" "$stamp" <<'PY'
import json, sys
from pathlib import Path
logs, stamp = Path(sys.argv[1]), sys.argv[2]
lines = []
changed = {p.name.removeprefix(f".refresh-{stamp}-"): p.read_text().strip()
           for p in sorted(logs.glob(f".refresh-{stamp}-*"))}
lines.append("- re-ingested (changed) documents: " + ", ".join(f"{k} {v}" for k, v in changed.items()))
for p in logs.glob(f".refresh-{stamp}-*"):
    p.unlink()
for name in ("jurisdictions", "basel", "quant"):
    path = logs / f"eval-{stamp}-{name}.json"
    if not path.is_file():
        lines.append(f"- {name}: no report")
        continue
    m = json.loads(path.read_text())["overall"]
    part = f"- {name}: recall@10 {m['recall_at_10']:.3f}, MRR {m['mrr']:.3f}"
    if m.get("section_recall_at_10") is not None:
        part += f", paragraph recall@10 {m['section_recall_at_10']:.3f}"
    lines.append(part)
# A warning, never a failure: names and counts only, the text stays out of the comment.
try:
    suspects = json.loads((logs / f"verify-{stamp}.json").read_text())["injection_suspects"]
    names = ", ".join(sorted({s["doc_key"] for s in suspects}))
    lines.append(f"- text that addresses the model (prompt injection?): {len(suspects)} chunk matches"
                 + (f" to read, in {names}" if suspects else ""))
except (OSError, ValueError, KeyError):
    lines.append("- text that addresses the model (prompt injection?): not checked")
print("\n".join(lines))
PY
)"
# Formulas, lists or annexes the texts lack: reported, not a failure of the batch.
summary="$summary
- texts against their sources: $(uv run kbase check-sources --summary)"
echo "=== $(date -Is) done, status=$status"
echo "$summary"

# Sources the catalogues read must not leave the deployed checkout modified.
dirty="$(git status --porcelain -- documents/ configs/)"
[ -n "$dirty" ] && summary="$summary
- the checkout has changes to review (new manifest entries?): $(echo "$dirty" | tr '\n' ' ')"

body="Monthly regulation refresh \`$stamp\` (infra/scripts/kbase-regulation-refresh.sh): status $([ $status = 0 ] && echo OK || echo FAILED).
$summary
Log: \`$log\`"
gh issue comment 71 --repo HadrienT/AgenticEnv --body "$body" || echo "could not comment on #71"
printf '%s\n' "$body" >&3
exit $status
