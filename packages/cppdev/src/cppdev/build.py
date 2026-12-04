from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from pathlib import Path

from cppdev.diagnostics import attach_unparsed_output, parse_compiler_output
from cppdev.errors import ToolMissingError
from cppdev.project import require_configured, resolve_build_dir, select_build_dir
from cppdev.runner import run_command
from cppdev.schemas import BuildReport, BuildRequest, ConfigureReport, ConfigureRequest

_DEFAULT_CONFIGURE_TIMEOUT_S = 300
_DEFAULT_BUILD_TIMEOUT_S = 900
_DEFAULT_MAX_WARNINGS = 20


def bounded_jobs(requested: int | None, *, default: int | None, maximum: int | None) -> int | None:
    """The parallelism to pass on: the caller's, else `default`, never above `maximum`.

    `None` means "do not pass one" (the tool's own default), which only happens when
    nothing at all bounds it.
    """
    jobs = requested if requested is not None else default
    if maximum is None:
        return jobs
    return maximum if jobs is None else min(jobs, maximum)


def configure(
    request: ConfigureRequest,
    *,
    root: Path,
    timeout_s: int = _DEFAULT_CONFIGURE_TIMEOUT_S,
    max_jobs: int | None = None,
    niceness: int | None = None,
    max_warnings: int = _DEFAULT_MAX_WARNINGS,
) -> ConfigureReport:
    """`cmake --preset <p>`. Regenerates `compile_commands.json`, the source of truth for WP03.

    A vcpkg-manifest project builds its missing ports during configure: `max_jobs` bounds
    them too (`VCPKG_MAX_CONCURRENCY`, unless the environment already sets it).
    """
    if shutil.which("cmake") is None:
        raise ToolMissingError("cmake not found on PATH", details={"tool": "cmake"})
    env: dict[str, str] | None = None
    if max_jobs is not None and "VCPKG_MAX_CONCURRENCY" not in os.environ:
        env = {**os.environ, "VCPKG_MAX_CONCURRENCY": str(max_jobs)}
    result = run_command(
        ["cmake", "--preset", request.preset],
        cwd=root,
        timeout_s=timeout_s,
        env=env,
        niceness=niceness,
    )
    combined = result.stdout + result.stderr
    diagnostics = parse_compiler_output(combined, workspace_root=root, max_warnings=max_warnings)
    attach_unparsed_output(
        diagnostics, combined, failed=result.returncode != 0, workspace_root=root
    )
    build_dir = resolve_build_dir(root, request.preset)
    compile_commands = build_dir / "compile_commands.json"
    return ConfigureReport(
        ok=result.returncode == 0,
        preset=request.preset,
        build_dir=str(build_dir),
        compile_commands_path=str(compile_commands) if compile_commands.is_file() else None,
        nice=niceness,
        duration_ms=result.duration_ms,
        diagnostics=diagnostics,
    )


def build(
    request: BuildRequest,
    *,
    root: Path,
    timeout_s: int = _DEFAULT_BUILD_TIMEOUT_S,
    max_jobs: int | None = None,
    niceness: int | None = None,
    preferred_build_dirs: Sequence[str] = (),
    max_warnings: int = _DEFAULT_MAX_WARNINGS,
    build_dir: Path | None = None,
) -> BuildReport:
    """Incremental build of one target by default (B3/B6); `clean` is opt-in, never implicit.

    Bounded: `--parallel` never exceeds `max_jobs` (and is `max_jobs` when the caller names
    none), and the build runs under `nice -n <niceness>`. `build_dir`, when given, is the
    tree to build (already selected by the caller, e.g. `cuda.build`).
    """
    if shutil.which("cmake") is None:
        raise ToolMissingError("cmake not found on PATH", details={"tool": "cmake"})
    preset = request.preset
    if build_dir is None:
        build_dir, preset = select_build_dir(
            root, preset=request.preset, preferred_build_dirs=preferred_build_dirs
        )
    require_configured(build_dir, preset=preset)
    jobs = bounded_jobs(request.jobs, default=max_jobs, maximum=max_jobs)

    if request.clean:
        clean_args = ["cmake", "--build", str(build_dir), "--target", "clean"]
        run_command(clean_args, cwd=root, timeout_s=timeout_s, niceness=niceness)

    args = ["cmake", "--build", str(build_dir)]
    if request.target is not None:
        args += ["--target", request.target]
    if jobs is not None:
        args += ["--parallel", str(jobs)]

    result = run_command(args, cwd=root, timeout_s=timeout_s, niceness=niceness)
    combined = result.stdout + result.stderr
    diagnostics = parse_compiler_output(combined, workspace_root=root, max_warnings=max_warnings)
    attach_unparsed_output(
        diagnostics, combined, failed=result.returncode != 0, workspace_root=root
    )
    return BuildReport(
        ok=result.returncode == 0,
        preset=preset,
        build_dir=str(build_dir),
        target=request.target,
        jobs=jobs,
        nice=niceness,
        duration_ms=result.duration_ms,
        diagnostics=diagnostics,
    )
