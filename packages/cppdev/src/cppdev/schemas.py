from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Severity = Literal["error", "warning"]
TestStatus = Literal["passed", "failed", "skipped", "crashed"]


class RelatedLocation(BaseModel):
    """A secondary source location attached to a diagnostic (e.g. a candidate declaration)."""

    file: str
    line: int
    note: str


class Diagnostic(BaseModel):
    """One condensed compiler diagnostic. Never carries a raw multi-hundred-line trace.

    nvcc reports no column; ptxas, nvlink and the linker report no source location at
    all: `tool` then names who emitted it.
    """

    severity: Severity
    file: str | None
    line: int | None
    column: int | None = None
    code: str | None = None
    tool: str | None = None
    message: str
    template_trace_omitted: int = 0
    related: list[RelatedLocation] = Field(default_factory=list)
    occurrences: int = 1


class DiagnosticsSummary(BaseModel):
    errors: int
    warnings: int
    first_error_file: str | None = None
    first_error_line: int | None = None


class DiagnosticsReport(BaseModel):
    """Errors are never truncated; warnings are, beyond `max_diagnostics`.

    Sections stay separate.
    """

    summary: DiagnosticsSummary
    errors: list[Diagnostic] = Field(default_factory=list)
    warnings: list[Diagnostic] = Field(default_factory=list)
    truncated_diagnostics: int = 0
    # Build steps Ninja reported as `FAILED:` (object or target paths).
    failed_steps: list[str] = Field(default_factory=list)
    # A failed command whose output held no error the parser knows: its last lines, so
    # that an unrecognised error is never silently lost.
    unparsed_output: str | None = None
    log_path: str | None = None


class ConfigureRequest(BaseModel):
    preset: str


class ConfigureReport(BaseModel):
    ok: bool
    preset: str
    build_dir: str
    compile_commands_path: str | None = None
    nice: int | None = None
    duration_ms: int
    diagnostics: DiagnosticsReport


class BuildRequest(BaseModel):
    # None: the first existing preferred build dir (configs/cppdev.yaml).
    preset: str | None = None
    target: str | None = None
    clean: bool = False
    # Capped by `build.parallelism_max`.
    jobs: int | None = Field(default=None, ge=1)


class BuildReport(BaseModel):
    ok: bool
    preset: str | None = None
    build_dir: str
    target: str | None = None
    # What actually ran: `--parallel <jobs>` under `nice -n <nice>` (None = not set).
    jobs: int | None = None
    nice: int | None = None
    duration_ms: int
    diagnostics: DiagnosticsReport


class AssertionFailure(BaseModel):
    """A test's first failed gtest assertion. `expected` and `actual` are the macro's two
    arguments in order, `ASSERT_NEAR(expected, actual, tolerance)`: gtest does not say which
    is the reference, and `message` names their expressions."""

    # ASSERT_EQ, ASSERT_NEAR, ASSERT_LT..., also for the EXPECT_ twin (gtest prints the same
    # text); FAIL, EXCEPTION, crash, timeout, or unknown.
    kind: str
    message: str
    expected: str | None = None
    actual: str | None = None
    tolerance: float | None = None
    delta: float | None = None
    # `file:line` as gtest prints it.
    location: str | None = None
    # The text streamed into the assertion (`<< "..."`).
    user_message: str | None = None
    # Assertions of the same test that failed after this one.
    more_failures: int = 0


class TestCaseResult(BaseModel):
    __test__ = False  # not a pytest test class

    name: str
    status: TestStatus
    duration_ms: int
    assertion: AssertionFailure | None = None


class TestRequest(BaseModel):
    __test__ = False  # not a pytest test class, just named after the `cpp.test` tool

    preset: str | None = None
    filter: str | None = None
    label: str | None = None
    exclude_label: str | None = None
    # Capped by `build.parallelism_max`; tests with a serial label always run with -j1.
    jobs: int | None = Field(default=None, ge=1)


class TestPass(BaseModel):
    """One `ctest` invocation. A selection that mixes serial-label tests (quant-modeling's
    `gpu`) with the others runs as two passes: the others in parallel, then those in series."""

    __test__ = False

    selection: str
    jobs: int | None = None
    total: int
    duration_ms: int
    exit_code: int


class TestReport(BaseModel):
    __test__ = False  # not a pytest test class, just named after the `cpp.test` tool

    ok: bool
    preset: str | None = None
    build_dir: str | None = None
    nice: int | None = None
    total: int
    passed: int
    failed: int
    skipped: int
    crashed: int
    duration_ms: int
    passes: list[TestPass] = Field(default_factory=list)
    cases: list[TestCaseResult] = Field(default_factory=list)
    # Whole output of each failed or crashed test, when the caller asked for it.
    failure_outputs: dict[str, str] = Field(default_factory=dict)
    # The same outputs, never cut, in a file under the build tree (`fit_report`).
    log_path: str | None = None
    # Why `ok` is false when no test failed: the selection matched no test.
    note: str | None = None


class ProjectInfo(BaseModel):
    presets: list[str]
    preset: str | None = None
    targets: list[str]
    build_dir: str | None = None
    configured: bool


class FormatRequest(BaseModel):
    paths: list[str]


class FormatViolation(BaseModel):
    file: str
    would_reformat: bool


class FormatReport(BaseModel):
    ok: bool
    violations: list[FormatViolation] = Field(default_factory=list)


class TidyRequest(BaseModel):
    paths: list[str]
    build_dir: str
    checks: str | None = None


class TidyReport(BaseModel):
    ok: bool
    diagnostics: DiagnosticsReport


class SanitizeRequest(BaseModel):
    preset: Literal["asan", "ubsan"]
    target: str
    args: list[str] = Field(default_factory=list)


class SanitizerFinding(BaseModel):
    kind: str
    file: str | None = None
    line: int | None = None
    message: str
    stack: list[str] = Field(default_factory=list)
    frames_omitted: int = 0


class SanitizeReport(BaseModel):
    ok: bool
    exit_code: int
    findings: list[SanitizerFinding] = Field(default_factory=list)


class CoverageRequest(BaseModel):
    preset: str
    target: str | None = None


class CoverageFile(BaseModel):
    path: str
    line_pct: float
    function_pct: float


class CoverageReport(BaseModel):
    ok: bool
    line_pct: float
    function_pct: float
    files: list[CoverageFile] = Field(default_factory=list)


class BenchRequest(BaseModel):
    preset: str
    filter: str | None = None
    reference_path: str | None = None
    threshold_pct: float = 10.0


class BenchResult(BaseModel):
    name: str
    time_ns: float
    reference_ns: float | None = None
    regression: bool = False


class BenchReport(BaseModel):
    ok: bool
    results: list[BenchResult] = Field(default_factory=list)
    llama_server_busy: bool = False


# --- cpp.affected (issue #98) ---------------------------------------------------------------


class AffectedFailure(BaseModel):
    # The script's title for the failure ("FAILED Suite.Test (Failed)", a failed ninja
    # command), None for a block of output alone (pytest's FAILURES section).
    title: str | None = None
    # The failed test's name when the title names one.
    test: str | None = None
    # Printed in full by the script; cut (head and tail kept) only beyond the report's
    # budget, `output_omitted_bytes` saying how much, the log having everything.
    output: str = ""
    output_omitted_bytes: int = 0


class AffectedStep(BaseModel):
    name: str  # "build (...)", "CPU suite (all)", "GPU suites", "pytest", "web lint"…
    summary: str  # the script's counts: "1638 passed, 1 failed, 3 skipped", "ok, 7 step(s)"
    passed: int | None = None
    failed: int | None = None
    skipped: int | None = None
    exit_code: int = 0
    duration_s: int | None = None
    failures: list[AffectedFailure] = Field(default_factory=list)


class AffectedReport(BaseModel):
    ok: bool
    exit_code: int
    level: str | None = None  # "1", "2 (--pr)"
    changed_files: int | None = None
    build_dir: str | None = None
    # What the script chose to run and why ("CPU: the whole suite (level 2)", …).
    selection: list[str] = Field(default_factory=list)
    steps: list[AffectedStep] = Field(default_factory=list)
    failed_tests: list[str] = Field(default_factory=list)
    result: str | None = None  # "all passed", "FAILED (GPU suite (all)), exit 8"
    log_path: str | None = None  # the whole run, every line of every step
    jobs: int | None = None
    nice: int | None = None
    duration_ms: int = 0
    # --dry-run: the steps the script would run, with their commands.
    plan: list[str] = Field(default_factory=list)
    # The script printed no summary this tool can read (a version before
    # quant-modeling#434, or a crash): the last lines of its output; `log_path` has all.
    unparsed_output: str | None = None
    note: str | None = None
