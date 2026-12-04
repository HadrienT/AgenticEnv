"""`cuda.test` (issue #99) on a real CMake/CTest tree whose `gpu`-labelled tests are shell
scripts: the GPU itself is faked, ctest, JUnit and the output handling are real."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import cppdev.cuda.test as cuda_test_mod
import pytest
from cppdev.cuda.schemas import GpuStatus
from cppdev.cuda.test import run_gpu_tests
from cppdev.errors import GpuUnavailableError
from cppdev.outputs import fit_outputs

needs_cmake = pytest.mark.skipif(
    not (shutil.which("cmake") and shutil.which("ctest")), reason="needs cmake and ctest"
)

_BIG_LINES = 20_000  # ~ 600 KB of output: past ctest's 300 KB cut


@pytest.fixture
def gpu_tree(tmp_path: Path) -> Path:
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(fixture LANGUAGES NONE)\n"
        "enable_testing()\n"
        'add_test(NAME cpu_only COMMAND sh -c "exit 1")\n'
        'add_test(NAME gpu_passes COMMAND sh -c "echo ok")\n'
        "add_test(NAME gpu_big_failure COMMAND sh -c "
        f"\"echo SETUP-START; seq {_BIG_LINES} | sed 's/^/line of device output /'; "
        "echo 'Expected equality of these values:'; echo ASSERTION-AT-THE-END; exit 1\")\n"
        "add_test(NAME gpu_oom COMMAND sh -c "
        "\"echo 'CUDA error: out of memory (cudaErrorMemoryAllocation)'; exit 2\")\n"
        "set_tests_properties(gpu_passes gpu_big_failure gpu_oom PROPERTIES LABELS gpu)\n",
        encoding="utf-8",
    )
    build = tmp_path / "build-cuda"
    subprocess.run(  # noqa: S603
        ["cmake", "-S", str(tmp_path), "-B", str(build)],
        check=True,
        capture_output=True,  # noqa: S607
    )
    return build


@pytest.fixture
def two_gpus(monkeypatch: pytest.MonkeyPatch) -> list[GpuStatus]:
    gpus = [GpuStatus(index=i, name="Tesla V100-PCIE-32GB", utilization_pct=0.0) for i in (0, 1)]
    monkeypatch.setattr(cuda_test_mod, "require_gpus", lambda expected: gpus)
    return gpus


def _run(build: Path, **overrides: object) -> cuda_test_mod.CudaTestReport:
    kwargs: dict[str, object] = {
        "build_dir": build,
        "preset": None,
        "label": "gpu",
        "filter": None,
        "timeout_s": 120,
        "niceness": 15,
        "expected_gpus": 2,
        "lock_file": str(build / "gpu.lock"),
        "lock_wait_s": 5,
    }
    return run_gpu_tests(**{**kwargs, **overrides})  # type: ignore[arg-type]


@needs_cmake
def test_only_gpu_tests_run_and_only_failures_carry_output(
    gpu_tree: Path, two_gpus: list[GpuStatus]
) -> None:
    report = _run(gpu_tree)

    assert report.ok is False
    assert (report.total, report.passed, report.failed) == (3, 1, 2)  # cpu_only never ran
    assert report.gpus == two_gpus
    assert report.selection == "label gpu"
    by_name = {f.name: f for f in report.failures}
    assert set(by_name) == {"gpu_big_failure", "gpu_oom"}
    assert by_name["gpu_oom"].out_of_memory is True
    assert by_name["gpu_big_failure"].out_of_memory is False
    assert report.note is not None and "1 failure(s) ran out of device memory" in report.note


@needs_cmake
def test_a_huge_failure_output_is_kept_whole_in_the_log(
    gpu_tree: Path, two_gpus: list[GpuStatus]
) -> None:
    report = _run(gpu_tree, max_failure_output_bytes=8192)

    big = next(f for f in report.failures if f.name == "gpu_big_failure")
    assert big.output.startswith("SETUP-START")
    assert "ASSERTION-AT-THE-END" in big.output  # the end survives the cut
    assert big.output_omitted_bytes > 500_000
    assert len(big.output) < 8192
    assert report.log_path is not None
    log = Path(report.log_path).read_text(encoding="utf-8")
    assert f"line of device output {_BIG_LINES}" in log  # past ctest's 300 KB cut
    assert "===== gpu_oom (failed)" in log
    assert Path(report.log_path).is_relative_to(gpu_tree / "cppdev" / "logs")


@needs_cmake
def test_a_filter_and_a_passing_run(gpu_tree: Path, two_gpus: list[GpuStatus]) -> None:
    report = _run(gpu_tree, filter="gpu_passes")

    assert report.ok is True
    assert (report.total, report.passed) == (1, 1)
    assert report.failures == [] and report.log_path is None
    assert report.selection == "label gpu, filter gpu_passes"


@needs_cmake
def test_no_matching_test_is_not_a_success(gpu_tree: Path, two_gpus: list[GpuStatus]) -> None:
    report = _run(gpu_tree, filter="nothing_like_this")

    assert report.ok is False
    assert report.total == 0
    assert report.note is not None and "no test carries label 'gpu'" in report.note


@needs_cmake
def test_missing_gpus_stop_the_run_before_ctest(
    gpu_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_gpu(expected: int) -> list[GpuStatus]:
        raise GpuUnavailableError("2 GPU(s) expected, nvidia-smi lists 1 (0: V100)")

    monkeypatch.setattr(cuda_test_mod, "require_gpus", no_gpu)
    with pytest.raises(GpuUnavailableError, match="lists 1"):
        _run(gpu_tree)
    assert not (gpu_tree / "cppdev").exists()


def test_outputs_that_fit_are_untouched() -> None:
    assert fit_outputs(["a" * 10, "b" * 20], 100) == [("a" * 10, 0), ("b" * 20, 0)]
    assert fit_outputs([], 10) == []


def test_outputs_over_budget_share_it_head_and_tail_kept() -> None:
    small, big = "s" * 100, "H" * 1000 + "m" * 50_000 + "T" * 1000

    (kept_small, cut_small), (kept_big, cut_big) = fit_outputs([small, big], 4096)

    assert (kept_small, cut_small) == (small, 0)
    assert kept_big.startswith("H" * 600) and kept_big.endswith("T" * 1000)
    assert cut_big == len(big) - 2048
    assert f"[... {cut_big} bytes omitted, see log_path ...]" in kept_big
