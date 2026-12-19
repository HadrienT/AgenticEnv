from __future__ import annotations

import re
import shutil
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

from corelib.errors import TimeoutError_

from cppdev.build import bounded_jobs
from cppdev.errors import ToolMissingError
from cppdev.gtest_output import parse_assertion, parse_output
from cppdev.outputs import fit_outputs, state_path
from cppdev.project import require_configured
from cppdev.runner import run_command
from cppdev.schemas import (
    AssertionFailure,
    TestCaseResult,
    TestPass,
    TestReport,
    TestRequest,
    TestStatus,
)

_DEFAULT_TIMEOUT_S = 900
_PRINT_LABELS_TIMEOUT_S = 30

# What ctest writes as the failure message of a test that died by a signal. It reports it as
# a <failure>, like a failed assertion, never as an <error>.
_CRASH_RE = re.compile(
    r"^(?:SEGFAULT|ILLEGAL|INTERRUPT|NUMERICAL|OTHER_FAULT|(?:Child|Subprocess) \w+)$",
    re.IGNORECASE,
)
# A failure shown inline keeps at least this many characters (`fit_report`).
_MIN_INLINE_OUTPUT = 512


def _assertion(message: str, output: str, status: TestStatus) -> AssertionFailure:
    """What failed: read in the test's own output, else in ctest's one-word reason."""
    parsed = parse_output(output) or parse_assertion(message)
    if parsed.kind != "unknown":
        return parsed
    if status == "crashed":
        return parsed.model_copy(update={"kind": "crash"})
    if message.strip() == "Timeout":  # the test's own ctest TIMEOUT
        return parsed.model_copy(update={"kind": "timeout"})
    return parsed


def _parse_junit(report_path: Path, outputs: dict[str, str] | None = None) -> list[TestCaseResult]:
    """The cases of a ctest JUnit report; with `outputs`, the output of every failed or
    crashed case is stored there by name."""
    root = ET.parse(report_path).getroot()  # noqa: S314 - our own ctest output, not untrusted input
    cases: list[TestCaseResult] = []
    for testcase in root.iter("testcase"):
        name = testcase.get("name", "?")
        duration_ms = int(float(testcase.get("time", "0")) * 1000)
        failure = testcase.find("failure")
        error = testcase.find("error")
        skipped = testcase.find("skipped")
        system_out = testcase.find("system-out")
        output = (system_out.text or "") if system_out is not None else ""
        status: TestStatus
        assertion: AssertionFailure | None = None
        if error is not None:
            status = "crashed"
            assertion = _assertion(error.get("message") or error.text or "", output, status)
        elif failure is not None:
            message = failure.get("message") or failure.text or ""
            status = "crashed" if _CRASH_RE.match(message.strip()) else "failed"
            assertion = _assertion(message, output, status)
        elif skipped is not None:
            status = "skipped"
        else:
            status = "passed"
        if outputs is not None and status in ("failed", "crashed"):
            outputs[name] = output
        cases.append(
            TestCaseResult(name=name, status=status, duration_ms=duration_ms, assertion=assertion)
        )
    return cases


@dataclass(frozen=True)
class _PlannedPass:
    selection: str
    label_args: tuple[str, ...]
    jobs: int | None


def _matching_labels(regex: str, labels: Sequence[str]) -> set[str] | None:
    """The labels `regex` matches as ctest would (a search, not a full match); `None` when
    Python cannot read the regex, so the caller makes no assumption about it."""
    try:
        compiled = re.compile(regex)
    except re.error:
        return None
    return {label for label in labels if compiled.search(label)}


def _present_labels(build_dir: Path, *, niceness: int | None) -> list[str] | None:
    """`ctest --print-labels`: every label a test of this build tree carries; `None` when
    ctest could not say."""
    result = run_command(
        ["ctest", "--test-dir", str(build_dir), "--print-labels"],
        cwd=build_dir,
        timeout_s=_PRINT_LABELS_TIMEOUT_S,
        niceness=niceness,
    )
    if result.returncode != 0:
        return None
    labels: list[str] = []
    in_list = False
    for line in result.stdout.splitlines():
        if line.strip() == "All Labels:":
            in_list = True
        elif in_list and line.startswith("  ") and line.strip():
            labels.append(line.strip())
    return labels


def plan_passes(
    request: TestRequest,
    *,
    present_labels: Sequence[str],
    serial_labels: Sequence[str],
    parallel_jobs: int | None,
) -> list[_PlannedPass]:
    """Splits a selection so that tests with a serial label never run concurrently.

    ctest semantics this relies on: several `-L` must all match (AND); several `-LE`
    exclude only a test every one of them matches (AND too), so exclusions are merged into
    one alternation instead.
    """
    label_args: tuple[str, ...] = ("-L", request.label) if request.label is not None else ()
    exclude = request.exclude_label
    serial = [label for label in serial_labels if label in present_labels]
    if not serial:
        exclude_args = ("-LE", exclude) if exclude is not None else ()
        return [_PlannedPass("selected tests", label_args + exclude_args, parallel_jobs)]

    serial_re = "^(" + "|".join(serial) + ")$"
    serial_names = ", ".join(serial)

    exclude_args = ("-LE", exclude) if exclude is not None else ()
    # Every serial label excluded by the caller: no serial test can be selected.
    if exclude is not None and _matching_labels(exclude, serial) == set(serial):
        return [_PlannedPass("selected tests", label_args + exclude_args, parallel_jobs)]

    serial_pass = _PlannedPass(
        f"labels {serial_names} (serial)",
        (*label_args, "-L", serial_re, *exclude_args),
        1,
    )
    # A label regex that matches serial labels only selects serial tests only.
    selected = _matching_labels(request.label, present_labels) if request.label else None
    if selected and selected <= set(serial):
        return [serial_pass]

    merged_exclude = f"({exclude})|({serial_re})" if exclude is not None else serial_re
    parallel_pass = _PlannedPass(
        f"all but labels {serial_names}", (*label_args, "-LE", merged_exclude), parallel_jobs
    )
    return [parallel_pass, serial_pass]


def run_tests(
    request: TestRequest,
    *,
    build_dir: Path,
    timeout_s: int = _DEFAULT_TIMEOUT_S,
    jobs_default: int | None = None,
    max_jobs: int | None = None,
    serial_labels: Sequence[str] = (),
    niceness: int | None = None,
    failure_output: bool = False,
) -> TestReport:
    """`ctest`, filtered by name/label (T1), never mutates source (T4).

    Bounded like the build: `-j` is the caller's or `jobs_default`, capped at `max_jobs`,
    under `nice -n <niceness>`. Tests carrying a `serial_labels` label run in a pass of
    their own with `-j1`. `timeout_s` covers every pass together.

    `failure_output` keeps the whole output of every failed or crashed test (ctest cuts
    it at 300 KB otherwise) in the report's `failure_outputs`.
    """
    if shutil.which("ctest") is None:
        raise ToolMissingError("ctest not found on PATH", details={"tool": "ctest"})

    require_configured(build_dir, preset=request.preset)
    deadline = monotonic() + timeout_s
    parallel_jobs = bounded_jobs(request.jobs, default=jobs_default, maximum=max_jobs)
    present = _present_labels(build_dir, niceness=niceness) if serial_labels else []
    if present is None:
        # Unknown labels must not lift the serial rule: assume they are all there (an
        # empty serial pass costs one ctest call).
        present = list(serial_labels)
    planned = plan_passes(
        request,
        present_labels=present,
        serial_labels=serial_labels,
        parallel_jobs=parallel_jobs,
    )

    cases: list[TestCaseResult] = []
    passes: list[TestPass] = []
    outputs: dict[str, str] | None = {} if failure_output else None
    for planned_pass in planned:
        remaining_s = int(deadline - monotonic())
        if remaining_s <= 0:
            raise TimeoutError_(
                f"ctest timed out after {timeout_s}s before the pass: {planned_pass.selection}",
                details={"timeout_s": timeout_s, "pass": planned_pass.selection},
            )
        pass_cases, test_pass = _run_pass(
            request,
            planned_pass,
            build_dir=build_dir,
            timeout_s=remaining_s,
            niceness=niceness,
            outputs=outputs,
        )
        cases += pass_cases
        passes.append(test_pass)

    note = _empty_selection_note(request, build_dir) if not cases else None
    passed = sum(1 for c in cases if c.status == "passed")
    failed = sum(1 for c in cases if c.status == "failed")
    skipped = sum(1 for c in cases if c.status == "skipped")
    crashed = sum(1 for c in cases if c.status == "crashed")
    return TestReport(
        # A run that selects no test is not a green run (a filter typo looks like one).
        # One pass may be empty (the serial `gpu` pass of a CPU-only filter); all may not.
        ok=bool(cases) and all(p.exit_code == 0 for p in passes),
        preset=request.preset,
        build_dir=str(build_dir),
        nice=niceness,
        total=len(cases),
        passed=passed,
        failed=failed,
        skipped=skipped,
        crashed=crashed,
        duration_ms=sum(p.duration_ms for p in passes),
        passes=passes,
        cases=cases,
        failure_outputs=outputs or {},
        note=note,
    )


def write_failure_log(path: Path, report: TestReport) -> None:
    """The whole output of every failed or crashed test of `report`."""
    sections = [
        f"===== {case.name} ({case.status})\n{report.failure_outputs.get(case.name, '')}"
        for case in report.cases
        if case.status in ("failed", "crashed")
    ]
    path.write_text("\n".join(sections), encoding="utf-8")


def fit_report(
    report: TestReport,
    *,
    build_dir: Path,
    state_dir: str,
    max_failure_output_bytes: int,
    max_listed_cases: int,
) -> TestReport:
    """`report` within what an MCP result can carry: the server replaces a longer one by
    `{"truncated": true}`, losing the failures with it. The failures' whole output goes to a
    log file; inline, the first ones share `max_failure_output_bytes`, each keeping its head
    and tail. Past `max_listed_cases`, `cases` keeps the failed tests first."""
    notes = [report.note] if report.note else []
    failed = [c for c in report.cases if c.status in ("failed", "crashed")]
    log_path: Path | None = None
    if failed:
        log_path = state_path(build_dir, state_dir, "logs", "cpp-test", ".log")
        write_failure_log(log_path, report)
    inline = failed[: max(1, max_failure_output_bytes // _MIN_INLINE_OUTPUT)]
    fitted = fit_outputs(
        [report.failure_outputs.get(c.name, "") for c in inline], max_failure_output_bytes
    )
    if len(inline) < len(failed) or any(omitted for _, omitted in fitted):
        notes.append(
            f"failure output cut: {len(inline)} of {len(failed)} failure(s) inline, each "
            "with its head and tail; log_path has every line"
        )
    cases = report.cases
    if len(cases) > max_listed_cases:
        rank = {"failed": 0, "crashed": 0, "skipped": 1, "passed": 2}
        by_interest = sorted(range(len(cases)), key=lambda i: (rank[cases[i].status], i))
        cases = [cases[i] for i in sorted(by_interest[:max_listed_cases])]
        notes.append(
            f"cases lists {len(cases)} of {report.total} tests, the failed ones first; the "
            "counts cover all of them"
        )
    return report.model_copy(
        update={
            "cases": cases,
            "failure_outputs": {c.name: text for c, (text, _) in zip(inline, fitted, strict=True)},
            "log_path": str(log_path) if log_path is not None else None,
            "note": "; ".join(notes) or None,
        }
    )


def _empty_selection_note(request: TestRequest, build_dir: Path) -> str:
    parts = [
        f"{flag} '{value}'"  # as given: repr() would double the backslashes
        for flag, value in (
            ("-R", request.filter),
            ("-L", request.label),
            ("-LE", request.exclude_label),
        )
        if value is not None
    ]
    selection = ", ".join(parts) if parts else "no filter"
    note = f"no test matched ({selection}) in {build_dir}: nothing ran"
    if request.filter is not None and "\\\\" in request.filter:
        note += (
            "; the filter holds a doubled backslash, which ctest reads as a literal "
            'backslash: `^Suite\\.` is written `"^Suite\\\\."` in JSON, once'
        )
    elif parts:
        note += f"; `ctest --test-dir {build_dir} -N` lists the tests"
    return note


def _run_pass(
    request: TestRequest,
    planned: _PlannedPass,
    *,
    build_dir: Path,
    timeout_s: int,
    niceness: int | None,
    outputs: dict[str, str] | None = None,
) -> tuple[list[TestCaseResult], TestPass]:
    with NamedTemporaryFile(suffix=".xml", delete=False) as tmp:
        junit_path = Path(tmp.name)
    try:
        args = ["ctest", "--test-dir", str(build_dir), "--output-junit", str(junit_path)]
        if request.filter is not None:
            args += ["-R", request.filter]
        args += planned.label_args
        if planned.jobs is not None:
            args += ["-j", str(planned.jobs)]
        if outputs is not None:
            args += ["--test-output-size-failed", "0"]  # 0: never cut
        result = run_command(args, cwd=build_dir, timeout_s=timeout_s, niceness=niceness)
        # Empty when ctest stopped before running anything (e.g. not a build tree).
        has_report = junit_path.is_file() and junit_path.stat().st_size > 0
        cases = _parse_junit(junit_path, outputs) if has_report else []
    finally:
        junit_path.unlink(missing_ok=True)
    return cases, TestPass(
        selection=planned.selection,
        jobs=planned.jobs,
        total=len(cases),
        duration_ms=result.duration_ms,
        exit_code=result.returncode,
    )
