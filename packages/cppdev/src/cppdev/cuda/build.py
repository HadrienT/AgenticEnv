"""`cuda.build`: `cpp.build` on the CUDA build tree, nvcc's diagnostics parsed."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from cppdev.build import build
from cppdev.cuda.schemas import CudaBuildReport
from cppdev.errors import ProjectDiscoveryError
from cppdev.project import read_cmake_cache, require_configured, select_build_dir
from cppdev.schemas import BuildRequest

_DEFAULT_TIMEOUT_S = 900


def cuda_build_dir(
    root: Path,
    *,
    preset: str | None,
    cuda_preset: str | None,
    preferred_build_dirs: Sequence[str] = (),
) -> tuple[Path, str | None]:
    """The CUDA build tree: the caller's preset, else the configured CUDA preset, else the
    first existing preferred tree; it must be configured with a CUDA compiler."""
    build_dir, resolved = select_build_dir(
        root, preset=preset or cuda_preset, preferred_build_dirs=preferred_build_dirs
    )
    require_configured(build_dir, preset=resolved)
    compiler = read_cmake_cache(build_dir).get("CMAKE_CUDA_COMPILER", "")
    if not compiler or compiler.endswith("NOTFOUND"):
        hint = f"configure the CUDA preset {cuda_preset!r}" if cuda_preset else "use a CUDA preset"
        raise ProjectDiscoveryError(
            f"build tree {build_dir} has no CUDA compiler configured (CMAKE_CUDA_COMPILER): {hint}",
            details={"build_dir": str(build_dir), "preset": resolved},
        )
    return build_dir, resolved


def cuda_build(
    request: BuildRequest,
    *,
    root: Path,
    cuda_preset: str | None = None,
    timeout_s: int = _DEFAULT_TIMEOUT_S,
    max_jobs: int | None = None,
    niceness: int | None = None,
    preferred_build_dirs: Sequence[str] = (),
    max_warnings: int = 20,
) -> CudaBuildReport:
    """Builds a target of the CUDA tree with `cpp.build`'s bounds (`--parallel` capped,
    `nice`). nvcc's, ptxas' and nvlink's errors are returned whole, warnings capped."""
    build_dir, preset = cuda_build_dir(
        root,
        preset=request.preset,
        cuda_preset=cuda_preset,
        preferred_build_dirs=preferred_build_dirs,
    )
    report = build(
        request.model_copy(update={"preset": preset}),
        root=root,
        timeout_s=timeout_s,
        max_jobs=max_jobs,
        niceness=niceness,
        max_warnings=max_warnings,
        build_dir=build_dir,
    )
    cache = read_cmake_cache(build_dir)
    return CudaBuildReport(
        **report.model_dump(),
        cuda_architectures=cache.get("CMAKE_CUDA_ARCHITECTURES") or None,
        cuda_compiler=cache.get("CMAKE_CUDA_COMPILER") or None,
    )
