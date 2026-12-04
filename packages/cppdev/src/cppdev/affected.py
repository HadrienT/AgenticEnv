"""`cpp.affected` (issue #98): the project's "tests a change affects" script, as data.

quant-modeling's `scripts/test_affected.py` picks the tests a change can affect (Ninja's
recorded dependencies, the GPU tests when the change reaches the CUDA code, the pytest
and web checks it touches), builds, runs them, and prints a compact summary
(quant-modeling#434): one line per step, every failure in full, the path of a log with
every line of the run. This module runs it bounded (nice, -j, the GPU lock, a timeout
that kills the whole run) and turns that summary into a report.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from corelib.errors import NotFoundError, TimeoutError_, ValidationError

from cppdev.cuda.gpu import gpu_lock
from cppdev.errors import ToolMissingError
from cppdev.outputs import fit_outputs, state_path
from cppdev.runner import run_command
from cppdev.schemas import AffectedFailure, AffectedReport, AffectedStep

# The script's lines (scripts/test_affected.py, `report()` and `finish()`).
_HEADER_RE = re.compile(
    r"^(?P<changed>\d+) changed file\(s\); build dir (?P<build>.+?); level (?P<level>.+)$"
)
_STEP_RE = re.compile(
    r"^== (?P<name>.+?): (?P<summary>.*?)(?:, exit (?P<exit>-?\d+))?, "
    r"(?P<duration>\d+ s|\d+ min \d+ s|\d+ h \d+ min)$"
)
_PLAN_RE = re.compile(r"^== (?P<name>.+?): (?P<command>.+)$")
_TITLE_PREFIX = "   "
_OUTPUT_PREFIX = "     "
_FAILED_TEST_RE = re.compile(r"^FAILED (?P<test>[^\s:][^\s]*)(?: \(.*\)| - .*)?$")
# pytest and vitest failures come as titles without output, then one block of detail for
# all of them; printed, the block follows the last title. Its banner tells it apart.
_DETAIL_BANNER_RE = re.compile(r"^=+ .+ =+$|^⎯+ ")
_COUNT_RE = {key: re.compile(rf"\b(\d+) {key}\b") for key in ("passed", "failed", "skipped")}
_DURATION_RE = re.compile(r"(\d+) (h|min|s)\b")
_SECONDS = {"h": 3600, "min": 60, "s": 1}
_UNPARSED_TAIL_LINES = 60


def _seconds(text: str) -> int:
    return sum(int(n) * _SECONDS[unit] for n, unit in _DURATION_RE.findall(text))


@dataclass
class _Failure:
    title: str | None
    lines: list[str] = field(default_factory=list)

    def close(self) -> list[AffectedFailure]:
        while self.lines and not self.lines[-1].strip():
            self.lines.pop()
        test = None
        if self.title is not None and (m := _FAILED_TEST_RE.match(self.title)) is not None:
            test = m.group("test")
        if self.title is not None and self.lines and _DETAIL_BANNER_RE.match(self.lines[0]):
            return [
                AffectedFailure(title=self.title, test=test),
                AffectedFailure(output="\n".join(self.lines)),
            ]
        return [AffectedFailure(title=self.title, test=test, output="\n".join(self.lines))]


@dataclass
class ParsedSummary:
    changed_files: int | None = None
    build_dir: str | None = None
    level: str | None = None
    selection: list[str] = field(default_factory=list)
    steps: list[AffectedStep] = field(default_factory=list)
    log: str | None = None
    result: str | None = None


def parse_summary(stdout: str) -> ParsedSummary:
    """The script's terminal output -> its steps, failures, log path and result line."""
    parsed = ParsedSummary()
    step: AffectedStep | None = None
    failure: _Failure | None = None

    def close_failure() -> None:
        nonlocal failure
        if failure is not None and step is not None:
            step.failures += failure.close()
        failure = None

    for line in stdout.splitlines():
        if step is not None and (line.startswith(_OUTPUT_PREFIX) or (not line and failure)):
            if failure is None:
                failure = _Failure(title=None)
            failure.lines.append(line[len(_OUTPUT_PREFIX) :])
            continue
        if step is not None and line.startswith(_TITLE_PREFIX) and line.strip():
            close_failure()
            failure = _Failure(title=line[len(_TITLE_PREFIX) :])
            continue
        close_failure()
        if not line.strip():
            continue
        if (m := _STEP_RE.match(line)) is not None:
            summary = m.group("summary")
            counts = {k: int(c.group(1)) if (c := r.search(summary)) else None
                      for k, r in _COUNT_RE.items()}  # fmt: skip
            step = AffectedStep(
                name=m.group("name"),
                summary=summary,
                exit_code=int(m.group("exit") or 0),
                duration_s=_seconds(m.group("duration")),
                **counts,
            )
            parsed.steps.append(step)
            continue
        step = None
        if (m := _HEADER_RE.match(line)) is not None:
            parsed.changed_files = int(m.group("changed"))
            parsed.build_dir, parsed.level = m.group("build"), m.group("level")
        elif line.startswith("full log: "):
            parsed.log = line.removeprefix("full log: ").strip()
        elif line.startswith("result: "):
            parsed.result = line.removeprefix("result: ").strip()
        else:
            parsed.selection.append(line.strip())
    close_failure()
    return parsed


def _interpreter(root: Path, python: str) -> str:
    configured = root / python
    if configured.is_file():
        return str(configured)
    found = shutil.which("python3")
    if found is None:
        raise ToolMissingError("python3 not found on PATH", details={"tool": "python3"})
    return found


def _guess_build_dir(root: Path, build_dir: str | None) -> Path:
    """The tree the script picks: --build-dir, else build-cuda/ when it exists, else build/."""
    if build_dir is not None:
        return root / build_dir
    return root / "build-cuda" if (root / "build-cuda").exists() else root / "build"


def run_affected(
    *,
    root: Path,
    pr: bool = False,
    base: str | None = None,
    files: Sequence[str] | None = None,
    commit_range: str | None = None,
    build_dir: str | None = None,
    dry_run: bool = False,
    jobs: int | None = None,
    timeout_s: int = 5400,
    niceness: int | None = None,
    script: str = "scripts/test_affected.py",
    python: str = ".venv/bin/python",
    lock_file: str | None = None,
    lock_wait_s: int = 600,
    state_dir: str = "cppdev",
    max_failure_output_bytes: int = 196_608,
) -> AffectedReport:
    """Runs `<root>/<script>` and returns its summary as a report: counts per step, every
    failure in full (within `max_failure_output_bytes`, the log keeping everything)."""
    if files and commit_range:
        raise ValidationError(
            "give files or range, not both (the script would ignore the range)", details={}
        )
    script_path = root / script
    if not script_path.is_file():
        raise NotFoundError(
            f"{script_path} not found: cpp.affected runs the project's own test selection "
            "script (quant-modeling's scripts/test_affected.py)",
            details={"script": str(script_path)},
        )
    argv = [_interpreter(root, python), str(script_path)]
    if pr:
        argv.append("--pr")
    if base is not None:
        argv += ["--base", base]
    if build_dir is not None:
        argv += ["--build-dir", build_dir]
    if commit_range is not None:
        argv += ["--range", commit_range]
    if files:
        argv += ["--files", *files]
    if dry_run:
        argv.append("--dry-run")
    if jobs is not None:
        argv += ["--jobs", str(jobs)]

    lock = None if dry_run else lock_file
    try:
        with gpu_lock(lock, wait_s=lock_wait_s, holder="cpp.affected"):
            run = run_command(argv, cwd=root, timeout_s=timeout_s, niceness=niceness)
    except TimeoutError_ as exc:
        latest = _guess_build_dir(root, build_dir) / "test-runs" / "latest.log"
        raise TimeoutError_(
            f"{exc.message}; what ran until then is in {latest}",
            details={**exc.details, "log": str(latest)},
        ) from exc

    parsed = parse_summary(run.stdout)
    report = AffectedReport(
        ok=run.returncode == 0,
        exit_code=run.returncode,
        level=parsed.level,
        changed_files=parsed.changed_files,
        build_dir=parsed.build_dir,
        selection=parsed.selection,
        jobs=jobs,
        nice=niceness,
        duration_ms=run.duration_ms,
    )
    if dry_run:
        report.plan = [line for line in parsed.selection if _PLAN_RE.match(line)]
        report.selection = [line for line in parsed.selection if not _PLAN_RE.match(line)]
        return report

    if parsed.result is None:
        # No summary: a script from before quant-modeling#434, or one that died.
        output = run.stdout + (f"\n{run.stderr}" if run.stderr.strip() else "")
        log = state_path(_guess_build_dir(root, build_dir), state_dir, "logs", "affected", ".log")
        log.write_text(output, encoding="utf-8")
        tail = [line for line in output.splitlines() if line.strip()][-_UNPARSED_TAIL_LINES:]
        report.selection = []
        report.unparsed_output = "\n".join(tail)
        report.log_path = str(log)
        report.note = (
            "the script printed no summary this tool reads (no 'result:' line): it predates "
            "quant-modeling#434's compact summary, or it died; its whole output is in log_path"
        )
        return report

    report.steps = parsed.steps
    report.result = parsed.result
    if parsed.log is not None:
        log_path = Path(parsed.log)
        report.log_path = str(log_path if log_path.is_absolute() else root / log_path)
    report.ok = run.returncode == 0 and parsed.result == "all passed"
    report.failed_tests = [f.test for s in parsed.steps for f in s.failures if f.test]

    failures = [f for s in report.steps for f in s.failures]
    fitted = fit_outputs([f.output for f in failures], max_failure_output_bytes)
    for failure, (text, omitted) in zip(failures, fitted, strict=True):
        failure.output, failure.output_omitted_bytes = text, omitted
    notes: list[str] = []
    if any(f.output_omitted_bytes for f in failures):
        notes.append(
            "failure output beyond the report's budget was cut in the middle of each failure: "
            "log_path has every line"
        )
    if not report.steps and "nothing to run" in parsed.selection:
        notes.append("no test depends on the change: nothing ran")
    report.note = "; ".join(notes) or None
    return report
