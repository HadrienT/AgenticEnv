#!/usr/bin/env bash
# Security gate then the conversion chain on a staging directory. Every step skips what
# is already done, so it can be rerun as downloads land.
# Usage: run_all.sh <staging-dir> <manifest.yaml> [gpus]
set -euo pipefail
S="$1"; MANIFEST="$2"; GPUS="${3:-0,1}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HOME/scihub-cli"
unset VIRTUAL_ENV
python3 "$HERE/secure.py" "$S/pdf" "$S/quarantine" "$S/secure-report.jsonl"
R=(uv run --with pyyaml python "$HERE/convert.py")
"${R[@]}" pipeline "$S" --gpus "$GPUS"
"${R[@]}" tables "$S"
"${R[@]}" vlm "$S" --gpus "$GPUS"
"${R[@]}" cross "$S" --gpus "$GPUS"
"${R[@]}" merge "$S" --manifest "$MANIFEST"
echo "run_all: done"
