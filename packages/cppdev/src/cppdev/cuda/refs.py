"""Saved references (`save_as` / `compare_to`): JSON files under the build tree, named by
a label, so that "before" and "after" a change compare without the caller handling paths."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from corelib.errors import NotFoundError, ValidationError

_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def reference_file(build_dir: Path, state_dir: str, kind: str, label: str) -> Path:
    """`<build_dir>/<state_dir>/references/<kind>/<label>.json`; a label is a plain name."""
    if not _LABEL_RE.match(label) or ".." in label:
        raise ValidationError(
            f"invalid reference label {label!r}: letters, digits, '.', '_' or '-' only",
            details={"label": label},
        )
    return build_dir / state_dir / "references" / kind / f"{label}.json"


def save_reference(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def load_reference(path: Path) -> dict[str, Any]:
    if not path.is_file():
        available = (
            sorted(p.stem for p in path.parent.glob("*.json")) if path.parent.is_dir() else []
        )
        raise NotFoundError(
            f"no saved reference {path.stem!r}; saved: {', '.join(available) or 'none'}",
            details={"path": str(path), "available": available},
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValidationError(f"reference {path} is not a JSON object", details={"path": str(path)})
    return data
