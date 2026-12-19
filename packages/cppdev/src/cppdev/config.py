"""Typed view of `configs/cppdev.yaml`. Loaded only at the MCP boundary (`cppdev_mcp.server`);
the functions in `cppdev.build`, `cppdev.test`… take plain keyword arguments and never read
YAML themselves (same convention as `qmharness.config`).

Every model forbids unknown keys: a misspelt setting (`paralellism_max`) must fail at startup,
not silently leave builds unbounded.
"""

from __future__ import annotations

import re
import string
from typing import Annotated, Literal

from corelib.config import load_yaml_config
from pydantic import BaseModel, ConfigDict, Field, model_validator

# A ctest label name, spliced into a `-L`/`-LE` regular expression: keep it to characters
# that mean nothing in a regex (no `.`, which would match any character).
LabelName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DiagnosticsConfig(_Strict):
    # Warnings are truncated beyond this; errors never are.
    max_warnings: int = Field(default=20, ge=0)


class BuildConfig(_Strict):
    # Upper bound on `cmake --build --parallel` (and on vcpkg's port builds during
    # configure). A caller's `jobs` is capped to it. `None` leaves the generator's default
    # (Ninja: every core + 2), which is what starved the host's services on 2026-11-25.
    parallelism_max: int | None = Field(default=None, ge=1)
    # `nice -n` applied to configure, build and ctest. `None` = the server's own priority.
    nice: int | None = Field(default=None, ge=0, le=19)
    # Build directories, relative to the project root, used when the caller names no preset
    # and no build dir: the first one that exists wins (quant-modeling: `build-cuda/`, its
    # only build tree on the server, which also holds the CPU tests).
    preferred_build_dirs: list[str] = Field(default_factory=list)


class TestConfig(_Strict):
    __test__ = False  # not a pytest test class

    # ctest `-j` when the caller passes none; still capped by `build.parallelism_max`.
    jobs_default: int | None = Field(default=None, ge=1)
    # Tests carrying one of these labels always run with `-j1`, whatever the caller asks:
    # quant-modeling's `gpu` tests share two cards with `llama-server`.
    serial_labels: list[LabelName] = Field(default_factory=list)
    # Inline output of the failed tests, all together, and tests listed by name: the MCP
    # server drops a result over its `max_result_bytes` (256 KiB) entirely. The log file the
    # report names has every failure whole.
    max_failure_output_bytes: int = Field(default=131_072, ge=1024)
    max_listed_cases: int = Field(default=200, ge=1)


class BenchConfig(_Strict):
    # Above this GPU utilisation, bench results are flagged `llama_server_busy`.
    gpu_busy_threshold_pct: float = Field(default=5.0, ge=0)
    # Regression if slower than the reference by more than this, unless the caller says.
    default_threshold_pct: float = Field(default=10.0, ge=0)


TimeUnit = Literal["ns", "us", "ms", "s"]


class CudaBenchRow(_Strict):
    """How to read one kind of line of a benchmark's text output.

    `pattern` is a regular expression searched in each line; its named groups feed `case`
    (a `str.format` template naming the row, e.g. `"{script}/{technique}"`), `times`
    (group -> unit: timings, compared with a threshold) and `values` (results, which must
    not move: compared exactly, or within `value_rel_tolerance`).
    """

    pattern: str
    case: str
    times: dict[str, TimeUnit] = Field(default_factory=dict)
    values: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _groups_exist(self) -> CudaBenchRow:
        try:
            groups = set(re.compile(self.pattern).groupindex)
        except re.error as exc:
            raise ValueError(f"invalid bench pattern {self.pattern!r}: {exc}") from exc
        used = {name for _, name, _, _ in string.Formatter().parse(self.case) if name}
        missing = (used | set(self.times) | set(self.values)) - groups
        if missing:
            raise ValueError(f"bench pattern {self.pattern!r} has no group {sorted(missing)}")
        if not self.times and not self.values:
            raise ValueError(f"bench row {self.case!r} measures nothing: give times or values")
        return self


class CudaBenchSpec(_Strict):
    # Arguments the benchmark runs with when the caller passes none.
    args: list[str] = Field(default_factory=list)
    rows: list[CudaBenchRow] = Field(min_length=1)
    # An environment variable naming a directory the benchmark writes result files to
    # (one number per line or per field): the tool points it at a scratch directory and
    # compares the files' numbers too.
    dump_env: str | None = None


class CudaSanitizeConfig(_Strict):
    # compute-sanitizer's --print-limit: findings printed (then deduplicated) per run.
    print_limit: int = Field(default=100, ge=1)
    # A gtest binary is run on a filter selecting at most this many tests, never the suite.
    max_tests: int = Field(default=10, ge=1)


class CudaProfileConfig(_Strict):
    top_kernels: int = Field(default=10, ge=1)
    # nsys's report importer. Debian's nsight-systems package ships it, but `nsys profile`
    # does not find it and leaves a .qdstrm: the tool then runs it itself.
    qdstrm_importer: str | None = None


class CudaKernelMetricsConfig(_Strict):
    # Launches of the kernel skipped before the one measured (warm-up, first-call compiles).
    launch_skip: int = Field(default=0, ge=0)
    sections: list[str] = Field(
        default_factory=lambda: ["SpeedOfLight", "Occupancy", "LaunchStats", "WarpStateStats"]
    )


class CudaBenchConfig(_Strict):
    # Relative gap below which a result value counts as unchanged; 0 = the same digits.
    value_rel_tolerance: float = Field(default=0.0, ge=0)
    benches: dict[str, CudaBenchSpec] = Field(default_factory=dict)


class CudaConfig(_Strict):
    # The configure preset of the CUDA build tree (quant-modeling: `cuda`, build-cuda/).
    preset: str | None = None
    # ctest label of the GPU tests.
    test_label: LabelName = "gpu"
    # The GPU test binary, relative to the build tree: `cuda.sanitize`'s default target.
    test_binary: str | None = None
    # GPUs `nvidia-smi` must list before GPU tests run; 0 = no check.
    expected_gpus: int = Field(default=0, ge=0)
    # A host-wide lock file: GPU runs (tests, sanitizer, profilers, benches) from every
    # session go one at a time. `None` = no lock.
    lock_file: str | None = None
    lock_wait_s: int = Field(default=600, ge=0)
    # cppdev's own files, relative to the build tree: saved references (`references/`),
    # logs of failed GPU tests (`logs/`), profiler reports (`reports/`).
    state_dir: str = "cppdev"
    # `cuda.resources` flags a kernel's stack frame from this size: below, a few scalars;
    # above, local arrays or spills (a binary does not tell them apart).
    stack_flag_bytes: int = Field(default=64, ge=1)
    # Inline output of failed GPU tests, all failures together; beyond it each is cut
    # (head and tail kept) and the full output stays in the log file the report names.
    max_failure_output_bytes: int = Field(default=131_072, ge=1024)
    sanitize: CudaSanitizeConfig = Field(default_factory=CudaSanitizeConfig)
    profile: CudaProfileConfig = Field(default_factory=CudaProfileConfig)
    kernel_metrics: CudaKernelMetricsConfig = Field(default_factory=CudaKernelMetricsConfig)
    bench: CudaBenchConfig = Field(default_factory=CudaBenchConfig)


class AffectedConfig(_Strict):
    """`cpp.affected` (issue #98): the project's own "tests a change affects" script."""

    # The script, relative to the project root, and the interpreter that runs it
    # (relative to the root too; `python3` on PATH when it does not exist).
    script: str = "scripts/test_affected.py"
    python: str = ".venv/bin/python"
    # The run can reach the GPU tests: it takes `cuda.lock_file` like the cuda.* tools.
    gpu_lock: bool = True
    # Inline output of the failures, all together. The MCP server drops a result over its
    # `max_result_bytes` (256 KiB) entirely: beyond this budget each failure keeps its
    # head and tail, and the script's own log has everything.
    max_failure_output_bytes: int = Field(default=196_608, ge=4096)
    # Seconds between two progress notifications while the run goes on: Claude Code aborts
    # a call silent for 30 min (quant-modeling#670), and a --pr run takes about an hour.
    heartbeat_s: int = Field(default=60, ge=1)


class CppdevConfig(_Strict):
    diagnostics: DiagnosticsConfig = Field(default_factory=DiagnosticsConfig)
    build: BuildConfig = Field(default_factory=BuildConfig)
    test: TestConfig = Field(default_factory=TestConfig)
    bench: BenchConfig = Field(default_factory=BenchConfig)
    cuda: CudaConfig = Field(default_factory=CudaConfig)
    affected: AffectedConfig = Field(default_factory=AffectedConfig)


def load_cppdev_config() -> CppdevConfig:
    return load_yaml_config("cppdev.yaml", CppdevConfig)
