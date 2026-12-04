"""`cuda.sanitize`: one GPU test (or a few, by gtest filter) under compute-sanitizer.

compute-sanitizer slows a program 10 to 100 times and reports a finding per thread: it
targets a filter selecting a handful of tests, never the suite, and identical findings
are folded together.
"""

from __future__ import annotations

import mmap
import re
import shutil
from pathlib import Path

from corelib.errors import NotFoundError, ValidationError

from cppdev.cuda.gpu import gpu_lock
from cppdev.cuda.names import strip_parameters
from cppdev.cuda.schemas import SanitizeReport, SanitizerHit, SanitizerTool
from cppdev.errors import ToolMissingError
from cppdev.runner import run_command

_DEFAULT_TIMEOUT_S = 1800
_LIST_TIMEOUT_S = 60
_MAX_DETAILS = 4

_MARK = "========="
_AT_RE = re.compile(
    r"^at (?P<function>.+?)\+0x(?P<pc>[0-9a-f]+)(?: in (?P<file>.+?):(?P<line>\d+))?$"
)
_THREAD_RE = re.compile(r"^by thread \((?P<thread>[\d,]+)\) in block \((?P<block>[\d,]+)\)")
_DEVICE_FRAME_RE = re.compile(
    r"^Device Frame:(?P<function>.+?)\+0x[0-9a-f]+(?: in (?P<file>.+?):(?P<line>\d+))?$"
)
_ACCESS_RE = re.compile(
    r"(?P<access>\w+ access) at (?P<function>.+?)\+0x[0-9a-f]+"
    r"(?: in (?P<file>.+?):(?P<line>\d+))?(?P<rest>.*)$"
)
_ERROR_SUMMARY_RE = re.compile(r"ERROR SUMMARY: (?P<count>\d+) errors?$")
_RACE_SUMMARY_RE = re.compile(r"RACECHECK SUMMARY: .*\((?P<count>\d+) errors?, \d+ warnings?\)")
_GTEST_FAILED_RE = re.compile(r"^\[  FAILED  \] (?P<name>[\w/]+\.[\w/]+)(?: \(\d+ ms\))?\s*$")


def is_gtest_binary(path: Path) -> bool:
    """Whether `path` links googletest: its flag names are in the binary. Asking the
    binary itself (`--gtest_list_tests`) is not safe: a benchmark reading positional
    arguments would start a full run instead."""
    with path.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        return data.find(b"gtest_list_tests") != -1


def list_gtests(path: Path, gtest_filter: str) -> list[str]:
    """The tests `gtest_filter` selects in `path`, as `Suite.Name`."""
    result = run_command(
        [str(path), "--gtest_list_tests", f"--gtest_filter={gtest_filter}"],
        cwd=path.parent,
        timeout_s=_LIST_TIMEOUT_S,
    )
    tests: list[str] = []
    suite = ""
    for line in result.stdout.splitlines():
        if not line.strip() or line.startswith(("Running main()", "Note:")):
            continue
        if not line.startswith(" "):
            suite = line.split("#", 1)[0].strip()
        else:
            tests.append(suite + line.split("#", 1)[0].strip())
    return tests


def _relative(file: str | None, line: str | None, root: Path) -> str | None:
    if file is None:
        return None
    path = Path(file)
    shown = (
        str(path.relative_to(root)) if path.is_absolute() and path.is_relative_to(root) else file
    )
    return f"{shown}:{line}"


def _relativize_text(text: str, root: Path) -> str:
    return text.replace(f"{root}/", "")


def parse_sanitizer_output(
    raw: str, *, root: Path
) -> tuple[list[SanitizerHit], int | None, list[str]]:
    """compute-sanitizer's report -> folded findings, its error count, and the failed
    gtest names in the program's own output."""
    findings: dict[tuple[str, str | None, str | None], SanitizerHit] = {}
    current: SanitizerHit | None = None
    current_pc: str | None = None
    total: int | None = None
    failed_tests: list[str] = []

    def close() -> None:
        nonlocal current, current_pc
        if current is not None:
            key = (current.kind, current.kernel, current.location or current_pc)
            if key in findings:
                findings[key].occurrences += 1
            else:
                findings[key] = current
        current, current_pc = None, None

    for line in raw.splitlines():
        if not line.startswith(_MARK):
            failed = _GTEST_FAILED_RE.match(line)
            if failed is not None and failed.group("name") not in failed_tests:
                failed_tests.append(failed.group("name"))
            continue
        body = line[len(_MARK) :]
        text = body.strip()
        if not text:
            close()
            continue
        top_level = len(body) - len(body.lstrip()) <= 1
        if top_level:
            close()
            if (summary := _ERROR_SUMMARY_RE.search(text)) is not None:
                total = int(summary.group("count")) if total is None else total
            elif (summary := _RACE_SUMMARY_RE.search(text)) is not None:
                total = int(summary.group("count"))
            elif not text.startswith(("COMPUTE-SANITIZER", "ERROR SUMMARY", "LEAK SUMMARY")):
                current = _start_finding(text, root)
                current_pc = None
            continue
        if current is None:
            continue
        if (at := _AT_RE.match(text)) is not None:
            current.kernel = strip_parameters(at.group("function"))
            current.location = _relative(at.group("file"), at.group("line"), root)
            current_pc = at.group("pc")
        elif (thread := _THREAD_RE.match(text)) is not None:
            current.thread, current.block = thread.group("thread"), thread.group("block")
        elif (frame := _DEVICE_FRAME_RE.match(text)) is not None:
            # Frames go innermost first: the last one is the kernel itself (the `at` line
            # may name a CUDA internal, e.g. __syncwarp's implementation).
            current.kernel = strip_parameters(frame.group("function"))
            file = frame.group("file")
            if file is not None and Path(file).is_absolute() and Path(file).is_relative_to(root):
                where = _relative(file, frame.group("line"), root)
                current.device_stack.append(f"{strip_parameters(frame.group('function'))} {where}")
        elif text.startswith(("Saved host backtrace", "Host Frame:", "in ")):
            continue
        elif len(current.details) < _MAX_DETAILS:
            current.details.append(_relativize_text(text, root))
    close()
    return list(findings.values()), total, failed_tests


def _start_finding(text: str, root: Path) -> SanitizerHit:
    """A finding's header line. racecheck names both accesses on it."""
    access = _ACCESS_RE.search(text)
    if access is not None and "Race reported" in text:
        prefix = text[: access.start()].removesuffix(" ").removesuffix("between").strip()
        return SanitizerHit(
            kind=f"{prefix.removeprefix('Error: ')} ({access.group('access')})",
            kernel=strip_parameters(access.group("function")),
            location=_relative(access.group("file"), access.group("line"), root),
        )
    return SanitizerHit(kind=_relativize_text(text.removeprefix("Error: "), root))


def run_sanitizer(
    *,
    build_dir: Path,
    root: Path,
    binary: str,
    tool: SanitizerTool,
    gtest_filter: str | None,
    args: list[str],
    leak_check: bool = False,
    print_limit: int = 100,
    max_tests: int = 10,
    timeout_s: int = _DEFAULT_TIMEOUT_S,
    niceness: int | None = None,
    lock_file: str | None = None,
    lock_wait_s: int = 600,
) -> SanitizeReport:
    """Runs `binary` (relative to the build tree) under `compute-sanitizer --tool <tool>`.
    A googletest binary needs `gtest_filter`, selecting 1 to `max_tests` tests."""
    if shutil.which("compute-sanitizer") is None:
        raise ToolMissingError(
            "compute-sanitizer not found on PATH", details={"tool": "compute-sanitizer"}
        )
    path = Path(binary) if Path(binary).is_absolute() else build_dir / binary
    if not path.is_file():
        raise NotFoundError(
            f"{path} not found: build it first (cuda.build)", details={"path": str(path)}
        )

    selected: int | None = None
    program_args = list(args)
    if is_gtest_binary(path):
        if not gtest_filter or gtest_filter.strip() in ("*", "*.*"):
            raise ValidationError(
                f"{path.name} is a test binary: give a gtest filter selecting at most "
                f"{max_tests} tests (compute-sanitizer never runs the whole suite)",
                details={"binary": binary},
            )
        tests = list_gtests(path, gtest_filter)
        if not tests:
            raise ValidationError(
                f"gtest filter {gtest_filter!r} selects no test of {path.name}",
                details={"filter": gtest_filter},
            )
        if len(tests) > max_tests:
            raise ValidationError(
                f"gtest filter {gtest_filter!r} selects {len(tests)} tests, more than "
                f"{max_tests}: narrow it (e.g. {tests[0]})",
                details={"filter": gtest_filter, "selected": len(tests)},
            )
        selected = len(tests)
        program_args = [f"--gtest_filter={gtest_filter}", *program_args]
    elif gtest_filter:
        raise ValidationError(
            f"{path.name} is not a googletest binary: pass its arguments in args, not a filter",
            details={"binary": binary},
        )

    command = [
        "compute-sanitizer",
        "--tool",
        tool,
        "--print-limit",
        str(print_limit),
        "--show-backtrace",
        "device",
    ]
    if leak_check and tool == "memcheck":
        command += ["--leak-check", "full"]
    command += [str(path), *program_args]
    with gpu_lock(
        lock_file, wait_s=lock_wait_s, holder=f"cuda.sanitize {tool} {gtest_filter or path.name}"
    ):
        result = run_command(command, cwd=build_dir, timeout_s=timeout_s, niceness=niceness)

    findings, total, failed_tests = parse_sanitizer_output(result.stdout + result.stderr, root=root)
    notes: list[str] = []
    if findings and all(f.location is None for f in findings):
        notes.append(
            "no file:line: the binary has no line info (configure with CMAKE_CUDA_FLAGS=-lineinfo)"
        )
    if total is not None and total > sum(f.occurrences for f in findings):
        notes.append(f"{total} errors in all, beyond the print limit of {print_limit}")
    if total is None:
        notes.append("compute-sanitizer printed no summary: the program may have crashed")
    return SanitizeReport(
        ok=result.returncode == 0 and not findings and (total or 0) == 0,
        tool=tool,
        binary=str(path.relative_to(build_dir)) if path.is_relative_to(build_dir) else str(path),
        filter=gtest_filter,
        tests_selected=selected,
        exit_code=result.returncode,
        total_errors=total,
        findings=findings,
        tests_failed=failed_tests,
        duration_ms=result.duration_ms,
        note="; ".join(notes) or None,
    )
