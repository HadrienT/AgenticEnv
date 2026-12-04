from __future__ import annotations

from pathlib import Path
from typing import Any

from cppdev.build import build as run_build
from cppdev.build import configure as run_configure
from cppdev.schemas import BuildRequest, ConfigureRequest

from cppdev_mcp.tools.dispatch import dispatch, tuning


def configure(root: str, preset: str) -> dict[str, Any]:
    """Run `cmake --preset <preset>` at low priority. Example: `preset="cuda"`."""

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        report = run_configure(
            ConfigureRequest(preset=preset),
            root=Path(root),
            timeout_s=timeout_s,
            max_jobs=settings.build.parallelism_max,
            niceness=settings.build.nice,
            max_warnings=settings.diagnostics.max_warnings,
        )
        return report.model_dump(mode="json")

    return dispatch("cpp.configure", _run)


def build(
    root: str,
    preset: str | None = None,
    target: str | None = None,
    clean: bool = False,
    jobs: int | None = None,
) -> dict[str, Any]:
    """Build a target (or all). Omit `preset` to use the project's main build tree.

    `jobs` is a parallelism count, capped by the server. Example: `target="quantModeling_tests"`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        request = BuildRequest(preset=preset, target=target, clean=clean, jobs=jobs)
        report = run_build(
            request,
            root=Path(root),
            timeout_s=timeout_s,
            max_jobs=settings.build.parallelism_max,
            niceness=settings.build.nice,
            preferred_build_dirs=settings.build.preferred_build_dirs,
            max_warnings=settings.diagnostics.max_warnings,
        )
        return report.model_dump(mode="json")

    return dispatch("cpp.build", _run)
