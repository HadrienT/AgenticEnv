"""`cpp.affected` (issue #98): the tests a change affects, through the project's own
`scripts/test_affected.py` (quant-modeling), with a structured result."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from cppdev.affected import guess_build_dir, run_affected
from cppdev.build import bounded_jobs
from mcp.server.mcpserver import Context

from cppdev_mcp.tools.dispatch import dispatch_with_heartbeat, tuning


async def affected(
    root: str,
    pr: bool = False,
    files: list[str] | None = None,
    commit_range: str | None = None,
    base: str | None = None,
    build_dir: str | None = None,
    dry_run: bool = False,
    jobs: int | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Build and run the tests a change can affect, as the project's
    scripts/test_affected.py selects them: by default the working tree against
    origin/main (level 1, while developing); `pr=True` for level 2 before a pull request
    (the whole CPU suite, the whole GPU suite when the CUDA code changed, the whole
    pytest when the API changed). `files` or `commit_range` (A..B) name the change
    instead; `dry_run` only shows the selection. Returns each step's counts, the failed
    tests with their whole output, and the path of the run's full log. A --pr run takes
    about an hour: the call sends a progress notification every minute until it returns.

    Example: `pr=True`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        report = run_affected(
            root=Path(root),
            pr=pr,
            base=base,
            files=files,
            commit_range=commit_range,
            build_dir=build_dir,
            dry_run=dry_run,
            jobs=bounded_jobs(
                jobs, default=settings.test.jobs_default, maximum=settings.build.parallelism_max
            ),
            timeout_s=timeout_s,
            niceness=settings.build.nice,
            script=settings.affected.script,
            python=settings.affected.python,
            lock_file=settings.cuda.lock_file if settings.affected.gpu_lock else None,
            lock_wait_s=settings.cuda.lock_wait_s,
            state_dir=settings.cuda.state_dir,
            max_failure_output_bytes=settings.affected.max_failure_output_bytes,
        )
        return report.model_dump(mode="json", exclude_defaults=True)

    log = guess_build_dir(Path(root), build_dir) / "test-runs" / "latest.log"

    def _describe(elapsed_s: float) -> str:
        minutes, seconds = divmod(int(elapsed_s), 60)
        return f"test_affected.py running for {minutes} min {seconds:02d} s; full log: {log}"

    return await dispatch_with_heartbeat(
        "cpp.affected",
        _run,
        ctx,
        interval_s=tuning().affected.heartbeat_s,
        describe=_describe,
    )
