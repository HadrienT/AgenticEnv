from __future__ import annotations

from pathlib import Path
from typing import Any

from cppdev.coverage import collect_coverage
from cppdev.schemas import CoverageRequest
from mcp.server.mcpserver import Context

from cppdev_mcp.tools.dispatch import dispatch_with_heartbeat, running


async def coverage(
    root: str, build_dir: str, preset: str, target: str | None = None, ctx: Context | None = None
) -> dict[str, Any]:
    """`gcovr` line/function coverage, in percent. Example: `build_dir="build/coverage"`."""

    def _run(timeout_s: int) -> dict[str, Any]:
        request = CoverageRequest(preset=preset, target=target)
        report = collect_coverage(
            request, build_dir=Path(build_dir), root=Path(root), timeout_s=timeout_s
        )
        return report.model_dump(mode="json")

    return await dispatch_with_heartbeat("cpp.coverage", _run, ctx, describe=running("gcovr"))
