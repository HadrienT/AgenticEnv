"""Runs in a child process: the only code that touches the `quantmodeling` extension.

A native module can hang without releasing the GIL or take the interpreter down with
a segfault, and an imported one stays cached past a rebuild. Keeping it in a process
of its own, one per run, makes all three harmless to the MCP server (WP15 §2). One
JSON request per stdin line, one JSON response per stdout line.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

_INPUT_ALIASES = {"maturity_years": "maturity"}


def _build_input(
    module: Any, input_class: str, inputs: dict[str, Any], *, greeks: bool = True
) -> Any:
    instance = getattr(module, input_class)()
    # A price check reads the price only; the greeks, by bump-and-reprice, can cost
    # ten times the price itself. A case's own `compute_greeks` still wins.
    if hasattr(instance, "compute_greeks"):
        instance.compute_greeks = greeks
    for name, value in inputs.items():
        if name == "option_type":
            instance.is_call = value == "call"
            continue
        field = _INPUT_ALIASES.get(name, name)
        if not hasattr(instance, field):
            raise ValueError(f"{input_class} has no field {field!r}")
        setattr(instance, field, _convert(getattr(instance, field), value, field))
    return instance


def _convert(current: Any, value: Any, field: str) -> Any:
    members = getattr(type(current), "__members__", None)
    if members is not None:
        # A pybind11 enum: cases name the member, e.g. `barrier_type: UpAndOut`.
        if value not in members:
            raise ValueError(f"{field} must be one of {sorted(members)}, not {value!r}")
        return members[value]
    # Sweeps hand over floats; pybind11 refuses them for integer fields.
    return type(current)(value)


def _load(module_path: Path) -> ModuleType:
    """The extension at this path, and no other: `import quantmodeling` would go
    through the target venv's editable-install finder, which recompiles the module
    when the sources changed (minutes, on someone else's unfinished work)."""
    spec = importlib.util.spec_from_file_location("quantmodeling", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["quantmodeling"] = module
    spec.loader.exec_module(module)
    return module


def _production(root: Path) -> Any:
    """`production_adapter.py`, next to this file, loaded by path (`-I`)."""
    spec = importlib.util.spec_from_file_location(
        "qmharness_production_adapter", Path(__file__).with_name("production_adapter.py")
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load production_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    return adapter


def _handle(module: Any, root: Path | None, request: dict[str, Any]) -> Any:
    if request["kind"] == "production":
        if root is None:
            raise ValueError("a production case needs the target repo's root")
        adapter = _ADAPTER.get("module") or _ADAPTER.setdefault("module", _production(root))
        return adapter.price(root, request["product"], request["model"], request["inputs"])
    function = getattr(module, request["function"])
    if request["kind"] == "price":
        instance = _build_input(
            module, request["input_class"], request["inputs"], greeks=request.get("greeks", True)
        )
        return function(instance)
    return function(**request["params"])


_ADAPTER: dict[str, Any] = {}


def main() -> None:
    module_path = Path(sys.argv[1])
    root = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    # The native module may print to stdout, which carries the responses.
    responses = sys.stdout
    sys.stdout = sys.stderr
    module = _load(module_path)
    for line in sys.stdin:
        try:
            response = {"ok": True, "result": _handle(module, root, json.loads(line))}
        except Exception as exc:  # noqa: BLE001 - reported to the parent, per request
            response = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        responses.write(json.dumps(response) + "\n")
        responses.flush()


if __name__ == "__main__":
    main()
