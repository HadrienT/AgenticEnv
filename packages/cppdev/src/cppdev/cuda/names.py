"""Kernel names as a person reads them: demangled, the parameter list dropped."""

from __future__ import annotations

import shutil
from collections.abc import Iterable
from pathlib import Path

from cppdev.runner import run_command

_DEMANGLE_TIMEOUT_S = 30
_BATCH = 200


def demangle(names: Iterable[str]) -> dict[str, str]:
    """mangled -> demangled, through `cu++filt` (else `c++filt`); names it cannot
    demangle, or every name when neither tool exists, map to themselves."""
    unique = list(dict.fromkeys(names))
    tool = shutil.which("cu++filt") or shutil.which("c++filt")
    result = {name: name for name in unique}
    if tool is None:
        return result
    for start in range(0, len(unique), _BATCH):
        batch = unique[start : start + _BATCH]
        out = run_command([tool, *batch], cwd=Path.cwd(), timeout_s=_DEMANGLE_TIMEOUT_S)
        lines = out.stdout.splitlines()
        if out.returncode == 0 and len(lines) == len(batch):
            result.update(zip(batch, lines, strict=True))
    return result


def strip_parameters(demangled: str) -> str:
    """`void ns::kernel<A, B>(int, double *)` -> `ns::kernel<A, B>`: the parameter list
    and the `void` return type say nothing a kernel's template arguments do not."""
    name = demangled.strip()
    if name.endswith(")"):
        depth = 0
        for i in range(len(name) - 1, -1, -1):
            if name[i] == ")":
                depth += 1
            elif name[i] == "(":
                depth -= 1
                if depth == 0:
                    name = name[:i]
                    break
    return name.removeprefix("void ").strip()


def readable_names(mangled: Iterable[str]) -> dict[str, str]:
    """mangled -> demangled without parameters."""
    return {raw: strip_parameters(name) for raw, name in demangle(mangled).items()}
