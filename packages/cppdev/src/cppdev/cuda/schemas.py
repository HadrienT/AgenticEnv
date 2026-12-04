"""Reports of the `cuda.*` tools. Compact on purpose: they are read by a model, and the CI
never runs them, so what they say must be enough to act on."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from cppdev.schemas import AssertionFailure, BuildReport, TestStatus

SanitizerTool = Literal["memcheck", "racecheck", "initcheck", "synccheck"]


class GpuProcess(BaseModel):
    pid: int
    name: str
    memory_mib: int | None = None


class GpuStatus(BaseModel):
    index: int
    name: str
    utilization_pct: float | None = None
    memory_used_mib: int | None = None
    memory_total_mib: int | None = None
    # Who holds memory on the card: llama-server, the site's pricing service…
    processes: list[GpuProcess] = Field(default_factory=list)


# --- cuda.build ---------------------------------------------------------------------------


class CudaBuildReport(BuildReport):
    # CMAKE_CUDA_ARCHITECTURES and the nvcc the tree was configured with.
    cuda_architectures: str | None = None
    cuda_compiler: str | None = None


# --- cuda.resources -----------------------------------------------------------------------


class KernelResources(BaseModel):
    """One kernel's static resources, as ptxas allocated them."""

    name: str
    arch: str | None = None
    registers: int
    # The register cap ptxas compiled under (`__launch_bounds__(threads, min_blocks)` or
    # `-maxrregcount`); None when only the hardware limit applies.
    register_cap: int | None = None
    # `__launch_bounds__`' thread count, when the kernel declares one.
    max_threads_per_block: int | None = None
    # Resident blocks per multiprocessor that the register file allows, at
    # `max_threads_per_block` threads a block (other limits not counted).
    blocks_per_sm_by_registers: int | None = None
    stack_bytes: int = 0
    shared_bytes: int = 0
    local_bytes: int = 0
    # Only a compile (`source`) reports spills; a binary does not record them.
    spill_store_bytes: int | None = None
    spill_load_bytes: int | None = None
    # "spills", "at_register_cap" (registers == cap: the cap binds), "stack_frame".
    flags: list[str] = Field(default_factory=list)
    occurrences: int = 1


class KernelChange(BaseModel):
    name: str
    # field -> [reference, now], only the fields that moved.
    changes: dict[str, list[int | None]]
    # "more_registers", "fewer_registers", "new_spills", "more_spills",
    # "occupancy_down", "occupancy_up", "cap_changed".
    flags: list[str] = Field(default_factory=list)


class ResourcesReport(BaseModel):
    ok: bool
    mode: Literal["binary", "source"]
    path: str
    kernels: list[KernelResources] = Field(default_factory=list)
    flagged: int = 0
    reference: str | None = None
    changed: list[KernelChange] = Field(default_factory=list)
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    saved_as: str | None = None
    note: str | None = None


# --- cuda.test ----------------------------------------------------------------------------


class CudaTestFailure(BaseModel):
    __test__ = False

    name: str
    status: TestStatus
    duration_ms: int
    assertion: AssertionFailure | None = None
    output: str = ""
    # Bytes cut from the middle of `output` to stay within the report's budget; the
    # full output is in the report's `log_path`.
    output_omitted_bytes: int = 0
    # The output mentions running out of device memory: with the cards shared, an
    # environment limit before a regression.
    out_of_memory: bool = False


class CudaTestReport(BaseModel):
    __test__ = False

    ok: bool
    build_dir: str
    selection: str
    nice: int | None = None
    gpus: list[GpuStatus] = Field(default_factory=list)
    total: int
    passed: int
    failed: int
    skipped: int
    crashed: int
    duration_ms: int
    failures: list[CudaTestFailure] = Field(default_factory=list)
    log_path: str | None = None
    note: str | None = None


# --- cuda.sanitize ------------------------------------------------------------------------


class SanitizerHit(BaseModel):
    """One compute-sanitizer finding, identical reports from other threads folded in."""

    kind: str
    kernel: str | None = None
    # file:line, when the binary carries line info (-lineinfo).
    location: str | None = None
    thread: str | None = None
    block: str | None = None
    # e.g. "Address 0x... is out of bounds", racecheck's other access.
    details: list[str] = Field(default_factory=list)
    # Device call stack, innermost first, frames of the project only.
    device_stack: list[str] = Field(default_factory=list)
    occurrences: int = 1


class SanitizeReport(BaseModel):
    ok: bool
    tool: SanitizerTool
    binary: str
    filter: str | None = None
    tests_selected: int | None = None
    exit_code: int
    # compute-sanitizer's own count, which includes errors beyond the print limit.
    total_errors: int | None = None
    findings: list[SanitizerHit] = Field(default_factory=list)
    tests_failed: list[str] = Field(default_factory=list)
    duration_ms: int
    note: str | None = None


# --- cuda.profile -------------------------------------------------------------------------


class KernelTime(BaseModel):
    name: str
    total_ms: float
    instances: int
    avg_us: float
    pct: float


class TransferTime(BaseModel):
    operation: str
    count: int
    total_ms: float
    total_mb: float | None = None


class ApiTime(BaseModel):
    name: str
    calls: int
    total_ms: float
    pct: float


class ProfileReport(BaseModel):
    ok: bool
    binary: str
    args: list[str]
    exit_code: int
    duration_ms: int
    kernel_time_ms: float
    kernels_distinct: int
    top_kernels: list[KernelTime] = Field(default_factory=list)
    transfers: list[TransferTime] = Field(default_factory=list)
    api_calls: list[ApiTime] = Field(default_factory=list)
    # The nsys report, to open in Nsight Systems' GUI.
    report_path: str | None = None
    note: str | None = None


# --- cuda.kernel_metrics ------------------------------------------------------------------


class RuleFinding(BaseModel):
    rule: str
    severity: str
    estimated_speedup_pct: float | None = None
    message: str


class KernelMetricsReport(BaseModel):
    ok: bool
    binary: str
    kernel: str
    launch_skip: int
    block_size: str | None = None
    grid_size: str | None = None
    registers_per_thread: float | None = None
    duration_us: float | None = None
    sm_throughput_pct: float | None = None
    memory_throughput_pct: float | None = None
    dram_throughput_pct: float | None = None
    l1_throughput_pct: float | None = None
    l2_throughput_pct: float | None = None
    theoretical_occupancy_pct: float | None = None
    achieved_occupancy_pct: float | None = None
    # The resource that caps resident blocks: registers, shared memory, warps or blocks.
    occupancy_limiter: str | None = None
    waves_per_sm: float | None = None
    warp_cycles_per_issued_instruction: float | None = None
    # compute- or memory-bound when that throughput reaches 60 % of peak, latency-bound
    # when neither does (the hpc-finance skill's classification).
    bound: Literal["compute", "memory", "latency"] | None = None
    findings: list[RuleFinding] = Field(default_factory=list)
    report_path: str | None = None


# --- cuda.bench ---------------------------------------------------------------------------


class BenchTime(BaseModel):
    name: str
    ms: float
    reference_ms: float | None = None
    change_pct: float | None = None
    regression: bool = False


class BenchValueChange(BaseModel):
    name: str
    now: str
    reference: str
    rel_diff: float | None = None


class BenchDumpChange(BaseModel):
    file: str
    values: int
    changed: int
    max_rel_diff: float | None = None


class BenchRun(BaseModel):
    bench: str
    args: list[str]
    exit_code: int
    duration_ms: int
    measurements: int
    times: list[BenchTime] = Field(default_factory=list)
    values_compared: int = 0
    value_changes: list[BenchValueChange] = Field(default_factory=list)
    dump_changes: list[BenchDumpChange] = Field(default_factory=list)
    # Results that differed between the repeats of this run.
    nondeterministic: list[str] = Field(default_factory=list)
    # Measurements of the reference that this run no longer produced.
    missing: list[str] = Field(default_factory=list)
    error: str | None = None


class BenchReport(BaseModel):
    ok: bool
    gpus: list[GpuStatus] = Field(default_factory=list)
    busy_gpus: list[int] = Field(default_factory=list)
    repeat: int = 1
    threshold_pct: float
    reference: str | None = None
    saved_as: str | None = None
    runs: list[BenchRun] = Field(default_factory=list)
    regressions: int = 0
    values_moved: int = 0
    note: str | None = None
