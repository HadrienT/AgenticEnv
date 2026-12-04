"""cppdev's own files under a build tree, and long outputs fitted to a result budget.

The MCP server replaces a result over `max_result_bytes` by `{"truncated": true}`: a tool
that may return long outputs (failed tests) fits them itself, and keeps them whole in a
log file under `<build_dir>/<state_dir>/logs/`.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path


def state_path(build_dir: Path, state_dir: str, kind: str, stem: str, suffix: str) -> Path:
    """A new, timestamped file `<build_dir>/<state_dir>/<kind>/<stem>-<time><suffix>`."""
    directory = build_dir / state_dir / kind
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}{suffix}"


def fit_outputs(outputs: Sequence[str], budget: int) -> list[tuple[str, int]]:
    """Each output whole while all of them fit in `budget` characters; beyond, each is cut to
    an equal share, its head and tail kept (a gtest failure prints its assertion near the
    end, the test's setup at the start). Returns (text, bytes omitted) pairs."""
    if sum(len(o) for o in outputs) <= budget or not outputs:
        return [(o, 0) for o in outputs]
    share = max(budget // len(outputs), 512)
    fitted: list[tuple[str, int]] = []
    for output in outputs:
        if len(output) <= share:
            fitted.append((output, 0))
            continue
        head, tail = share // 3, share - share // 3
        omitted = len(output) - head - tail
        marker = f"\n[... {omitted} bytes omitted, see log_path ...]\n"
        fitted.append(
            (
                f"{output[:head]}{marker}{output[-tail:]}",
                omitted,
            )
        )
    return fitted
