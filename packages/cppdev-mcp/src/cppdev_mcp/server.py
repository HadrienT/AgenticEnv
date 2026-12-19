from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cppdev.config import CppdevConfig
from mcp.server import MCPServer

from cppdev_mcp.schemas import McpServerConfig
from cppdev_mcp.tools import (
    affected,
    analyze,
    bench,
    build,
    coverage,
    cuda,
    dispatch,
    format,
    sanitize,
    targets,
    test,
)

_DESCRIPTIONS: dict[str, str] = {
    "cpp.configure": "Run cmake --preset <preset> for the target C++ project, at low priority.",
    "cpp.build": (
        "Build a CMake target (or all) at low CPU priority with bounded parallelism; errors "
        "are returned whole, warnings capped. Omit preset to build the project's main tree "
        "(e.g. build-cuda/). Prefer it to running cmake --build in a shell."
    ),
    "cpp.test": (
        "Run ctest on a configured build at low priority with bounded parallelism; tests with "
        "a serial label (e.g. gpu) always run one at a time. Returns counts, each failed "
        "test's assertion (values, location, message) and output; ok is false when the "
        "selection matches no test. Omit preset and build_dir to use the project's main tree."
    ),
    "cpp.targets": (
        "List CMake presets, the project's build targets (executables, libraries, custom "
        "targets; Ninja or Makefiles), and configure state (of the project's main build "
        "tree when no preset is given)."
    ),
    "cpp.format_check": "Check clang-format compliance without rewriting files.",
    "cpp.tidy": "Run clang-tidy static analysis over the given source paths.",
    "cpp.sanitize": "Run an ASan/UBSan-instrumented binary and parse its findings.",
    "cpp.coverage": "Collect gcovr line/function coverage for a build directory.",
    "cpp.bench": "Run a Google Benchmark binary and compare against a reference.",
    "cpp.affected": (
        "Build and run the tests a change affects (the project's scripts/test_affected.py: "
        "working tree by default, pr=True before a pull request) at low priority. Returns "
        "counts per step, every failed test with its whole output, and the full log's path. "
        "Prefer it to running test_affected.py in a shell."
    ),
    "cuda.build": (
        "Build a target of the CUDA build tree (e.g. build-cuda/) at low priority with bounded "
        "parallelism; nvcc, ptxas, nvlink and host-compiler errors are returned whole, "
        "warnings capped. Prefer it to running cmake --build in a shell."
    ),
    "cuda.resources": (
        "Per-kernel registers, register cap, stack/shared/local memory and spills, from a "
        "built binary (fast) or a recompiled .cu file (exact spills); flags spills, kernels "
        "at their register cap, and changes against a saved run (save_as/compare_to)."
    ),
    "cuda.test": (
        "Run the GPU-labelled tests one at a time after checking both GPUs are visible; "
        "reports GPU load and memory holders, counts, and the full output of failed tests "
        "only, flagging out-of-memory failures (the cards are shared)."
    ),
    "cuda.sanitize": (
        "Run one GPU test or a small gtest filter under compute-sanitizer (memcheck, "
        "racecheck, initcheck, synccheck); returns folded findings: kind, kernel, "
        "file:line, thread/block."
    ),
    "cuda.profile": (
        "nsys timeline of one run of a binary of the CUDA tree: GPU time by kernel (top N), "
        "transfers, costliest CUDA API calls. A short table, not the raw report."
    ),
    "cuda.kernel_metrics": (
        "ncu on one launch of one named kernel: duration, throughput, occupancy and its "
        "limiter, compute/memory/latency-bound, ncu's suggestions. Slow: one kernel only."
    ),
    "cuda.bench": (
        "Run the project's GPU benchmarks (refused while a GPU is busy) and compare with a "
        "saved run: timing regressions past a threshold, result values that moved, results "
        "that differ between repeats."
    ),
}

# Sync handlers, and async ones that report progress: every tool that can run for the
# client's 30-min idle limit (quant-modeling#670, issue #135).
_HANDLERS: dict[str, Callable[..., Any]] = {
    "cpp.configure": build.configure,
    "cpp.build": build.build,
    "cpp.test": test.test,
    "cpp.targets": targets.targets,
    "cpp.format_check": format.format_check,
    "cpp.tidy": analyze.tidy,
    "cpp.sanitize": sanitize.sanitize,
    "cpp.coverage": coverage.coverage,
    "cpp.bench": bench.bench,
    "cpp.affected": affected.affected,
    "cuda.build": cuda.build,
    "cuda.resources": cuda.resources,
    "cuda.test": cuda.test,
    "cuda.sanitize": cuda.sanitize,
    "cuda.profile": cuda.profile,
    "cuda.kernel_metrics": cuda.kernel_metrics,
    "cuda.bench": cuda.bench,
}


def build_server(config: McpServerConfig, tuning: CppdevConfig | None = None) -> MCPServer:
    """Registers only the tools listed in `config.tools_allowlist` (M1/M8 boundary).

    `tuning` is `configs/cppdev.yaml` (parallelism cap, nice, build layout); `main` always
    passes it.
    """
    dispatch.init(config, tuning)
    server = MCPServer(config.name)
    for name, handler in _HANDLERS.items():
        if name in config.tools_allowlist:
            server.tool(name=name, description=_DESCRIPTIONS[name])(handler)
    return server


def main() -> None:
    from corelib.config import load_yaml_config
    from corelib.mcp_http import run_server
    from cppdev.config import load_cppdev_config

    config = load_yaml_config("mcp/cppdev.yaml", McpServerConfig)
    server = build_server(config, load_cppdev_config())
    run_server(server, transport=config.transport, host=config.host, port=config.port)


if __name__ == "__main__":
    main()
