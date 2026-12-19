from __future__ import annotations

from pathlib import Path
from typing import Any

from cppdev.project import select_build_dir
from cppdev.schemas import TestRequest
from cppdev.test import fit_report
from cppdev.test import run_tests as run_ctest

from cppdev_mcp.tools.dispatch import dispatch, tuning


def test(
    root: str,
    preset: str | None = None,
    build_dir: str | None = None,
    filter: str | None = None,
    label: str | None = None,
    exclude_label: str | None = None,
    jobs: int | None = None,
) -> dict[str, Any]:
    """Run `ctest` on a configured build. Omit `preset` and `build_dir` to use the project's
    main build tree; a relative `build_dir` is relative to `root`.

    `filter`, `label` and `exclude_label` are ctest regexes (`-R`, `-L`, `-LE`). `jobs` is a
    parallelism count, capped by the server; serial-label tests (e.g. `gpu`) always run -j1.
    A failed test comes with its assertion (values, location, streamed message) and its
    output (`failure_outputs`; `log_path` has it whole).
    Example: `filter="^HestonTest\\."`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        resolved_dir, resolved_preset = select_build_dir(
            Path(root),
            preset=preset,
            build_dir=build_dir,
            preferred_build_dirs=settings.build.preferred_build_dirs,
        )
        request = TestRequest(
            preset=resolved_preset,
            filter=filter,
            label=label,
            exclude_label=exclude_label,
            jobs=jobs,
        )
        report = run_ctest(
            request,
            build_dir=resolved_dir,
            timeout_s=timeout_s,
            jobs_default=settings.test.jobs_default,
            max_jobs=settings.build.parallelism_max,
            serial_labels=settings.test.serial_labels,
            niceness=settings.build.nice,
            failure_output=True,
        )
        report = fit_report(
            report,
            build_dir=resolved_dir,
            state_dir=settings.cuda.state_dir,
            max_failure_output_bytes=settings.test.max_failure_output_bytes,
            max_listed_cases=settings.test.max_listed_cases,
        )
        return report.model_dump(mode="json")

    return dispatch("cpp.test", _run)
