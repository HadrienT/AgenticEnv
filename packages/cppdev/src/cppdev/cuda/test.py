"""`cuda.test`: the GPU-labelled ctest tests, one at a time, after a look at the GPUs."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from cppdev.cuda.gpu import gpu_lock, require_gpus
from cppdev.cuda.schemas import CudaTestFailure, CudaTestReport
from cppdev.cuda.state import state_path
from cppdev.schemas import TestReport, TestRequest
from cppdev.test import run_tests

_DEFAULT_TIMEOUT_S = 1800

# How the CUDA runtime, the driver API and the project's own checks say "no memory left".
_OUT_OF_MEMORY_RE = re.compile(
    r"out of memory|cudaErrorMemoryAllocation|CUDA_ERROR_OUT_OF_MEMORY", re.IGNORECASE
)


def fit_outputs(outputs: Sequence[str], budget: int) -> list[tuple[str, int]]:
    """Each output whole while all of them fit in `budget` bytes; beyond, each is cut to
    an equal share, its head and tail kept (a gtest failure prints its assertion near the
    end, the test's setup at the start). Returns (text, bytes omitted) pairs."""
    if sum(len(o) for o in outputs) <= budget or not outputs:
        return [(o, 0) for o in outputs]
    share = max(budget // len(outputs), 512)
    fitted: list[tuple[str, int]] = []
    for output in outputs:
        if len(output) <= share:
            fitted.append((output, 0))
            continue
        head, tail = share // 3, share - share // 3
        omitted = len(output) - head - tail
        marker = f"\n[... {omitted} bytes omitted, see log_path ...]\n"
        fitted.append(
            (
                f"{output[:head]}{marker}{output[-tail:]}",
                omitted,
            )
        )
    return fitted


def _write_log(path: Path, report: TestReport) -> None:
    sections = [
        f"===== {name} ({status})\n{report.failure_outputs.get(name, '')}"
        for name, status in (
            (c.name, c.status) for c in report.cases if c.status in ("failed", "crashed")
        )
    ]
    path.write_text("\n".join(sections), encoding="utf-8")


def run_gpu_tests(
    *,
    build_dir: Path,
    preset: str | None,
    label: str,
    filter: str | None,
    timeout_s: int = _DEFAULT_TIMEOUT_S,
    niceness: int | None = None,
    expected_gpus: int = 0,
    lock_file: str | None = None,
    lock_wait_s: int = 600,
    state_dir: str = "cppdev",
    max_failure_output_bytes: int = 131_072,
) -> CudaTestReport:
    """`ctest -L <label> -j1` on the CUDA tree: counts, and the full output of the failed
    tests only. Checks first that `expected_gpus` GPUs are visible, and reports their load:
    the cards are shared with `llama-server` and the site, and a test that runs out of
    device memory is flagged as such."""
    gpus = require_gpus(expected_gpus)
    request = TestRequest(preset=preset, filter=filter, label=f"^{label}$", jobs=1)
    with gpu_lock(lock_file, wait_s=lock_wait_s, holder=f"cuda.test {filter or label}"):
        report = run_tests(
            request,
            build_dir=build_dir,
            timeout_s=timeout_s,
            jobs_default=1,
            max_jobs=1,
            serial_labels=[label],
            niceness=niceness,
            failure_output=True,
        )

    failed_cases = [c for c in report.cases if c.status in ("failed", "crashed")]
    log_path: Path | None = None
    if failed_cases:
        log_path = state_path(build_dir, state_dir, "logs", "cuda-test", ".log")
        _write_log(log_path, report)
    outputs = [report.failure_outputs.get(c.name, "") for c in failed_cases]
    failures = [
        CudaTestFailure(
            name=case.name,
            status=case.status,
            duration_ms=case.duration_ms,
            assertion=case.assertion,
            output=text,
            output_omitted_bytes=omitted,
            out_of_memory=_OUT_OF_MEMORY_RE.search(full) is not None,
        )
        for case, full, (text, omitted) in zip(
            failed_cases, outputs, fit_outputs(outputs, max_failure_output_bytes), strict=True
        )
    ]

    notes: list[str] = []
    if report.total == 0:
        notes.append(
            f"no test carries label {label!r}{f' and matches {filter!r}' if filter else ''}"
        )
    oom = sum(1 for f in failures if f.out_of_memory)
    if oom:
        notes.append(
            f"{oom} failure(s) ran out of device memory: the cards are shared (see gpus), "
            "an environment limit unless the test depends on the change"
        )
    selection = f"label {label}" + (f", filter {filter}" if filter else "")
    return CudaTestReport(
        ok=report.ok and report.total > 0,
        build_dir=str(build_dir),
        selection=selection,
        nice=niceness,
        gpus=gpus,
        total=report.total,
        passed=report.passed,
        failed=report.failed,
        skipped=report.skipped,
        crashed=report.crashed,
        duration_ms=report.duration_ms,
        failures=failures,
        log_path=str(log_path) if log_path is not None else None,
        note="; ".join(notes) or None,
    )
