"""The `cuda.*` tools (issue #99): quant-modeling's GPU backend on the server's V100s.

Every tool works on the CUDA build tree (`cuda.preset` in configs/cppdev.yaml, build-cuda/
for quant-modeling) unless the caller names another preset, keeps `build.nice`, and runs
the GPU one job at a time (`cuda.lock_file`). Binaries are named relative to that tree.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from corelib.errors import ValidationError
from cppdev.cuda.bench import run_benches
from cppdev.cuda.build import cuda_build, cuda_build_dir
from cppdev.cuda.profiling import kernel_metrics as run_kernel_metrics
from cppdev.cuda.profiling import profile_timeline
from cppdev.cuda.resources import kernel_resources
from cppdev.cuda.sanitize import run_sanitizer
from cppdev.cuda.schemas import SanitizerTool
from cppdev.cuda.test import run_gpu_tests
from cppdev.schemas import BuildRequest
from mcp.server.mcpserver import Context

from cppdev_mcp.tools.dispatch import dispatch, dispatch_with_heartbeat, running, tuning


def _tree(root: str, preset: str | None) -> tuple[Path, str | None]:
    settings = tuning()
    return cuda_build_dir(
        Path(root),
        preset=preset,
        cuda_preset=settings.cuda.preset,
        preferred_build_dirs=settings.build.preferred_build_dirs,
    )


async def build(
    root: str,
    target: str | None = None,
    preset: str | None = None,
    clean: bool = False,
    jobs: int | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Build a target of the CUDA tree (or all of it). `jobs` is capped by the server.

    Example: `target="quantModeling_gpu_tests"`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        report = cuda_build(
            BuildRequest(preset=preset, target=target, clean=clean, jobs=jobs),
            root=Path(root),
            cuda_preset=settings.cuda.preset,
            timeout_s=timeout_s,
            max_jobs=settings.build.parallelism_max,
            niceness=settings.build.nice,
            preferred_build_dirs=settings.build.preferred_build_dirs,
            max_warnings=settings.diagnostics.max_warnings,
        )
        return report.model_dump(mode="json")

    return await dispatch_with_heartbeat(
        "cuda.build", _run, ctx, describe=running(f"build of {target or 'everything'}")
    )


def resources(
    root: str,
    binary: str | None = None,
    source: str | None = None,
    kernel: str | None = None,
    compare_to: str | None = None,
    save_as: str | None = None,
    preset: str | None = None,
) -> dict[str, Any]:
    """Per-kernel registers, stack, shared/local memory and register cap. Give `binary`
    (built file, relative to the CUDA tree; fast, no spill counts) or `source` (a .cu file,
    relative to root; recompiled into a scratch dir, ~10-60 s, exact spills). `kernel` is a
    regex on demangled names. `save_as`/`compare_to` are labels of saved runs.

    Example: `binary="libquantModeling.a", kernel="logical_block_kernel", save_as="before"`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        build_dir, _ = _tree(root, preset)
        report = kernel_resources(
            root=Path(root),
            build_dir=build_dir,
            binary=binary,
            source=source,
            kernel_filter=kernel,
            compare_to=compare_to,
            save_as=save_as,
            state_dir=settings.cuda.state_dir,
            timeout_s=timeout_s,
            niceness=settings.build.nice,
            stack_flag_bytes=settings.cuda.stack_flag_bytes,
        )
        return report.model_dump(mode="json", exclude_defaults=True)

    return dispatch("cuda.resources", _run)


async def test(
    root: str, filter: str | None = None, preset: str | None = None, ctx: Context | None = None
) -> dict[str, Any]:
    """Run the GPU-labelled ctest tests one at a time (-j1), after checking the GPUs are
    visible; returns their load, counts, and the full output of failed tests only.
    `filter` is a ctest -R regex. The whole suite takes about 10 min, up to an hour when the
    kernel cache is cold: the call sends progress until it returns.

    Example: `filter="^GpuVanillaTest\\."`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        build_dir, resolved = _tree(root, preset)
        report = run_gpu_tests(
            build_dir=build_dir,
            preset=resolved,
            label=settings.cuda.test_label,
            filter=filter,
            timeout_s=timeout_s,
            niceness=settings.build.nice,
            expected_gpus=settings.cuda.expected_gpus,
            lock_file=settings.cuda.lock_file,
            lock_wait_s=settings.cuda.lock_wait_s,
            state_dir=settings.cuda.state_dir,
            max_failure_output_bytes=settings.cuda.max_failure_output_bytes,
        )
        return report.model_dump(mode="json")

    return await dispatch_with_heartbeat("cuda.test", _run, ctx, describe=running("GPU tests"))


async def sanitize(
    root: str,
    filter: str | None = None,
    tool: SanitizerTool = "memcheck",
    binary: str | None = None,
    args: list[str] | None = None,
    leak_check: bool = False,
    preset: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Run one GPU test (or a few) under compute-sanitizer: `tool` is memcheck, racecheck,
    initcheck or synccheck. On a test binary (default: the GPU tests), `filter` is a gtest
    filter selecting at most a handful of tests, never the suite. Findings are folded
    (kind, kernel, file:line, thread/block).

    Example: `filter="GpuVanillaTest.MatchesCpuTwin", tool="racecheck"`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        build_dir, _ = _tree(root, preset)
        target = binary or settings.cuda.test_binary
        if target is None:
            raise ValidationError("name the binary (no cuda.test_binary configured)", details={})
        report = run_sanitizer(
            build_dir=build_dir,
            root=Path(root),
            binary=target,
            tool=tool,
            gtest_filter=filter,
            args=args or [],
            leak_check=leak_check,
            print_limit=settings.cuda.sanitize.print_limit,
            max_tests=settings.cuda.sanitize.max_tests,
            timeout_s=timeout_s,
            niceness=settings.build.nice,
            lock_file=settings.cuda.lock_file,
            lock_wait_s=settings.cuda.lock_wait_s,
        )
        return report.model_dump(mode="json", exclude_defaults=True)

    return await dispatch_with_heartbeat(
        "cuda.sanitize", _run, ctx, describe=running(f"compute-sanitizer {tool}")
    )


def profile(
    root: str, binary: str, args: list[str] | None = None, preset: str | None = None
) -> dict[str, Any]:
    """nsys timeline of one run of `binary` (relative to the CUDA tree): GPU time by kernel
    (top N), host/device transfers, costliest CUDA API calls; the .nsys-rep is kept.

    Example: `binary="qm_script_jit_bench", args=["0.2", "0", "barrier_bs"]`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        build_dir, _ = _tree(root, preset)
        report = profile_timeline(
            build_dir=build_dir,
            binary=binary,
            args=args or [],
            top_kernels=settings.cuda.profile.top_kernels,
            qdstrm_importer=settings.cuda.profile.qdstrm_importer,
            state_dir=settings.cuda.state_dir,
            timeout_s=timeout_s,
            niceness=settings.build.nice,
            lock_file=settings.cuda.lock_file,
            lock_wait_s=settings.cuda.lock_wait_s,
        )
        return report.model_dump(mode="json")

    return dispatch("cuda.profile", _run)


def kernel_metrics(
    root: str,
    binary: str,
    kernel: str,
    args: list[str] | None = None,
    launch_skip: int | None = None,
    preset: str | None = None,
) -> dict[str, Any]:
    """ncu on one launch of one kernel: duration, SM/memory throughput, occupancy and what
    limits it, compute/memory/latency-bound, ncu's suggestions. `kernel` is a regex on the
    demangled name with template arguments (e.g. `logical_block_kernel<.*VanillaSobol`);
    works for run-time-compiled kernels too. `launch_skip` skips warm-up launches (default
    from the config); lower it for a kernel the program launches only a few times.

    Example: `binary="qm_gpu_bench", kernel="logical_block_kernel", args=["1e-3"],
    launch_skip=1`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        build_dir, _ = _tree(root, preset)
        metrics = settings.cuda.kernel_metrics
        report = run_kernel_metrics(
            build_dir=build_dir,
            binary=binary,
            args=args or [],
            kernel=kernel,
            launch_skip=launch_skip if launch_skip is not None else metrics.launch_skip,
            sections=metrics.sections,
            state_dir=settings.cuda.state_dir,
            timeout_s=timeout_s,
            niceness=settings.build.nice,
            lock_file=settings.cuda.lock_file,
            lock_wait_s=settings.cuda.lock_wait_s,
        )
        return report.model_dump(mode="json")

    return dispatch("cuda.kernel_metrics", _run)


async def bench(
    root: str,
    benches: list[str] | None = None,
    args: list[str] | None = None,
    repeat: int = 1,
    threshold_pct: float | None = None,
    compare_to: str | None = None,
    save_as: str | None = None,
    allow_busy: bool = False,
    preset: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Run the configured GPU benchmarks (all, or those named in `benches`), refusing while
    a GPU is busy. With `compare_to` (a label saved by `save_as`), flags timings slower by
    more than `threshold_pct` (a percentage) and any result value that moved. `repeat`
    runs each bench N times: median times, and results must be identical across runs.

    Example: `benches=["qm_script_jit_bench"], repeat=2, save_as="before"`.
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        settings = tuning()
        build_dir, _ = _tree(root, preset)
        report = run_benches(
            build_dir=build_dir,
            specs=settings.cuda.bench.benches,
            benches=benches,
            args=args,
            repeat=repeat,
            threshold_pct=(
                threshold_pct if threshold_pct is not None else settings.bench.default_threshold_pct
            ),
            value_rel_tolerance=settings.cuda.bench.value_rel_tolerance,
            busy_threshold_pct=settings.bench.gpu_busy_threshold_pct,
            allow_busy=allow_busy,
            compare_to=compare_to,
            save_as=save_as,
            state_dir=settings.cuda.state_dir,
            timeout_s=timeout_s,
            niceness=settings.build.nice,
            lock_file=settings.cuda.lock_file,
            lock_wait_s=settings.cuda.lock_wait_s,
        )
        return report.model_dump(mode="json")

    return await dispatch_with_heartbeat(
        "cuda.bench", _run, ctx, describe=running("GPU benchmarks")
    )
