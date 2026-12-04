"""cppdev's files under a build tree: `<build_dir>/<state_dir>/{references,logs,reports}`."""

from __future__ import annotations

import time
from pathlib import Path


def state_path(build_dir: Path, state_dir: str, kind: str, stem: str, suffix: str) -> Path:
    """A new, timestamped file `<build_dir>/<state_dir>/<kind>/<stem>-<time><suffix>`."""
    directory = build_dir / state_dir / kind
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}{suffix}"
