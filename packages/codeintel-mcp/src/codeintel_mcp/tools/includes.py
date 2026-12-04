from __future__ import annotations

from pathlib import Path
from typing import Any

from codeintel.errors import IndexUnavailableError
from codeintel.includes import build_includes
from codeintel.schemas import IncludesRequest

from codeintel_mcp.tools import dispatch as dispatch_mod
from codeintel_mcp.tools.dispatch import dispatch


def includes(
    root: str,
    file: str,
    direction: str = "includes",
    max_depth: int = 1,
    max_results: int = 200,
    build_dir: str | None = None,
) -> dict[str, Any]:
    """`#include` graph of `file`. `direction`: `"includes"` or `"included_by"`.

    Includes resolve through the `-I`/`-isystem` directories of the build tree's
    `compile_commands.json`; without one, only paths relative to the including file do.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        try:
            compile_commands_dir: Path | None = dispatch_mod.compile_commands_dir(root, build_dir)
        except IndexUnavailableError:
            compile_commands_dir = None
        report = build_includes(
            IncludesRequest(
                file=file,
                direction=direction,
                max_depth=max_depth,
                max_results=max_results,
            ),
            root=Path(root),
            compile_commands_dir=compile_commands_dir,
        )
        return report.model_dump(mode="json")

    return dispatch("code.includes", _run)
