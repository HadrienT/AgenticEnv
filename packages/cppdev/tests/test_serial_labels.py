"""ctest is bounded (issue #97): `-j` defaults to the configured value, is capped, and tests
with a serial label (quant-modeling's `gpu`) never run concurrently."""

from __future__ import annotations

import subprocess
from pathlib import Path

import cppdev.test as test_mod
import pytest
from cppdev.errors import ProjectDiscoveryError
from cppdev.runner import CommandResult, run_command
from cppdev.schemas import TestRequest
from cppdev.test import plan_passes, run_tests

_GPU = "^(gpu)$"


def _plan(
    present: list[str], *, serial: tuple[str, ...] = ("gpu",), jobs: int | None = 16, **request: str
) -> list[tuple[tuple[str, ...], int | None]]:
    passes = plan_passes(
        TestRequest(**request),
        present_labels=present,
        serial_labels=serial,
        parallel_jobs=jobs,
    )
    return [(p.label_args, p.jobs) for p in passes]


def test_without_serial_labels_in_the_build_one_parallel_pass() -> None:
    assert _plan(["pricing"]) == [((), 16)]


def test_a_serial_label_not_configured_changes_nothing() -> None:
    assert _plan(["gpu"], serial=()) == [((), 16)]


def test_an_unfiltered_run_splits_gpu_tests_into_a_serial_pass() -> None:
    assert _plan(["gpu"]) == [(("-LE", _GPU), 16), (("-L", _GPU), 1)]


def test_selecting_the_gpu_label_runs_one_serial_pass() -> None:
    assert _plan(["gpu", "pricing"], label="gpu") == [(("-L", "gpu", "-L", _GPU), 1)]


def test_a_label_shared_with_gpu_tests_still_runs_those_serially() -> None:
    assert _plan(["gpu", "pricing"], label="pricing") == [
        (("-L", "pricing", "-LE", _GPU), 16),
        (("-L", "pricing", "-L", _GPU), 1),
    ]


def test_excluding_gpu_leaves_one_parallel_pass() -> None:
    assert _plan(["gpu"], exclude_label="gpu") == [(("-LE", "gpu"), 16)]


def test_a_caller_exclusion_is_merged_into_one_alternation() -> None:
    # Several -LE only exclude tests every regex matches: they must not be repeated.
    assert _plan(["gpu", "slow"], exclude_label="slow") == [
        (("-LE", f"(slow)|({_GPU})"), 16),
        (("-L", _GPU, "-LE", "slow"), 1),
    ]


def test_a_label_regex_python_cannot_read_falls_back_to_the_safe_split() -> None:
    assert _plan(["gpu"], label="[") == [
        (("-L", "[", "-LE", _GPU), 16),
        (("-L", "[", "-L", _GPU), 1),
    ]


# --- against a real ctest -------------------------------------------------------------

_OVERLAP_TEST = (
    'add_test(NAME {name} COMMAND sh -c "mkdir lock && sleep 0.5 && rmdir lock")\n'
    'set_tests_properties({name} PROPERTIES LABELS "gpu")\n'
)


@pytest.fixture
def gpu_project(tmp_path: Path) -> Path:
    """Two CPU tests and three `gpu` tests; a `gpu` test fails if another one runs at the
    same time (they share a lock directory), as concurrent kernels would share the cards."""
    cmake = (
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(fixture LANGUAGES NONE)\n"
        "enable_testing()\n"
        "add_test(NAME cpu_a COMMAND true)\n"
        "add_test(NAME cpu_b COMMAND true)\n"
        + "".join(_OVERLAP_TEST.format(name=f"gpu_{i}") for i in range(3))
    )
    (tmp_path / "CMakeLists.txt").write_text(cmake, encoding="utf-8")
    build_dir = tmp_path / "build-cuda"
    subprocess.run(
        ["cmake", "-S", str(tmp_path), "-B", str(build_dir)], check=True, capture_output=True
    )
    return build_dir


def test_gpu_tests_run_one_at_a_time_while_the_others_run_in_parallel(
    gpu_project: Path,
) -> None:
    report = run_tests(
        TestRequest(),
        build_dir=gpu_project,
        jobs_default=16,
        max_jobs=24,
        serial_labels=["gpu"],
        niceness=15,
    )

    assert report.ok is True, report
    assert (report.total, report.passed) == (5, 5)
    assert [(p.jobs, p.total) for p in report.passes] == [(16, 2), (1, 3)]
    assert report.nice == 15


def test_the_fixture_does_detect_concurrent_gpu_tests(gpu_project: Path) -> None:
    """Without the serial label, -j8 overlaps the gpu tests: the check above is meaningful."""
    report = run_tests(TestRequest(label="gpu"), build_dir=gpu_project, jobs_default=8)

    assert report.ok is False
    assert report.failed >= 1


def test_a_caller_asking_for_gpu_tests_in_parallel_is_overridden(gpu_project: Path) -> None:
    report = run_tests(
        TestRequest(label="gpu", jobs=8),
        build_dir=gpu_project,
        jobs_default=16,
        serial_labels=["gpu"],
    )

    assert report.ok is True, report
    assert [(p.jobs, p.total) for p in report.passes] == [(1, 3)]


def test_cpu_jobs_are_capped(gpu_project: Path) -> None:
    report = run_tests(
        TestRequest(exclude_label="gpu", jobs=96),
        build_dir=gpu_project,
        jobs_default=16,
        max_jobs=24,
        serial_labels=["gpu"],
    )

    assert [(p.jobs, p.total) for p in report.passes] == [(24, 2)]


def test_an_unconfigured_tree_says_to_configure(tmp_path: Path) -> None:
    with pytest.raises(ProjectDiscoveryError, match="not configured"):
        run_tests(TestRequest(preset="cuda"), build_dir=tmp_path / "build-cuda")


def test_labels_ctest_cannot_list_keep_gpu_tests_serial(
    gpu_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_print_labels(args: list[str], **kwargs: object) -> CommandResult:
        if "--print-labels" in args:
            return CommandResult(tuple(args), 1, "", "boom", 0)
        return run_command(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(test_mod, "run_command", failing_print_labels)

    report = run_tests(TestRequest(), build_dir=gpu_project, jobs_default=16, serial_labels=["gpu"])

    assert report.ok is True, report
    assert [(p.jobs, p.total) for p in report.passes] == [(16, 2), (1, 3)]
