from __future__ import annotations

from pathlib import Path
from typing import Any

from cppdev.bench import run_bench as run_benchmark
from cppdev.schemas import BenchRequest
from mcp.server.mcpserver import Context

from cppdev_mcp.tools.dispatch import dispatch_with_heartbeat, running, tuning


async def bench(
    root: str,
    binary: str,
    preset: str,
    filter: str | None = None,
    reference_path: str | None = None,
    threshold_pct: float | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Google Benchmark run vs. a reference. `threshold_pct` is a percentage, e.g. `10.0` = 10%;
    omitted, the server's default applies.

    Example: `binary="build/bench/microbench", threshold_pct=10.0`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning().bench
        request = BenchRequest(
            preset=preset,
            filter=filter,
            reference_path=reference_path,
            threshold_pct=(
                threshold_pct if threshold_pct is not None else settings.default_threshold_pct
            ),
        )
        report = run_benchmark(
            request,
            binary=Path(binary),
            root=Path(root),
            timeout_s=timeout_s,
            gpu_busy_threshold_pct=settings.gpu_busy_threshold_pct,
        )
        return report.model_dump(mode="json")

    return await dispatch_with_heartbeat("cpp.bench", _run, ctx, describe=running(binary))
