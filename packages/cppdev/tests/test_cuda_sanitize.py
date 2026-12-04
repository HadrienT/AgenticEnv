"""`cuda.sanitize` (issue #99). Fixtures are real compute-sanitizer 2024.1 output
(`--print-limit 3 --show-backtrace device`), paths moved under /workspace."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import cppdev.cuda.sanitize as sanitize_mod
import pytest
from corelib.errors import ValidationError
from cppdev.cuda.gpu import query_gpus
from cppdev.cuda.sanitize import is_gtest_binary, parse_sanitizer_output, run_sanitizer

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path("/workspace")


def _parse(name: str) -> tuple[list[sanitize_mod.SanitizerHit], int | None, list[str]]:
    return parse_sanitizer_output((FIXTURES / name).read_text(encoding="utf-8"), root=ROOT)


def test_memcheck_findings_from_many_threads_fold_into_one() -> None:
    (hit,), total, _ = _parse("sanitizer_memcheck_san_li.txt")

    assert hit.kind == "Invalid __global__ write of size 8 bytes"
    assert (hit.kernel, hit.location) == ("oob", "src/gpu/san.cu:2")
    assert (hit.thread, hit.block) == ("0,0,0", "0,0,0")  # the first thread is kept
    assert hit.occurrences == 3  # the three printed: --print-limit 3
    assert hit.details[0].endswith("is out of bounds")
    assert total == 129  # compute-sanitizer's own count, past the print limit


def test_without_line_info_a_finding_keeps_its_kernel() -> None:
    (hit,), _, _ = _parse("sanitizer_memcheck_san_nl.txt")

    assert hit.kernel == "oob"
    assert hit.location is None


def test_racecheck_names_both_accesses() -> None:
    (hit,), total, _ = _parse("sanitizer_racecheck_san_li.txt")

    assert hit.kind == "Race reported (Write access)"
    assert (hit.kernel, hit.location) == ("race", "src/gpu/san.cu:3")
    assert any("Read access" in d and "[256 hazards]" in d for d in hit.details)
    assert all("/workspace" not in d for d in hit.details)
    assert total == 1


def test_initcheck_reports_uninitialised_reads() -> None:
    (hit,), total, _ = _parse("sanitizer_initcheck_san_li.txt")

    assert hit.kind.startswith("Uninitialized __global__ memory read")
    assert hit.location == "src/gpu/san.cu:4"
    assert total == 64


def test_synccheck_names_the_kernel_not_the_cuda_internal() -> None:
    (hit,), total, _ = _parse("sanitizer_synccheck_sync.txt")

    assert hit.kind == "Barrier error detected. Invalid arguments."
    assert hit.kernel == "badwarp"
    assert hit.location == "src/gpu/sync.cu:2"
    assert hit.device_stack == ["badwarp src/gpu/sync.cu:2"]  # system headers dropped
    assert total == 1


def test_a_clean_run_and_the_failed_gtests_of_the_program() -> None:
    raw = (
        "========= COMPUTE-SANITIZER\n"
        "[ RUN      ] GpuVanillaTest.MatchesCpuTwin\n"
        "[  FAILED  ] GpuVanillaTest.MatchesCpuTwin (12 ms)\n"
        "[  FAILED  ] 1 test, listed below:\n"
        "[  FAILED  ] GpuVanillaTest.MatchesCpuTwin\n"
        "========= ERROR SUMMARY: 0 errors\n"
    )

    hits, total, failed = parse_sanitizer_output(raw, root=ROOT)

    assert hits == []
    assert total == 0
    assert failed == ["GpuVanillaTest.MatchesCpuTwin"]


def test_a_gtest_binary_is_recognised_without_running_it(tmp_path: Path) -> None:
    gtest = tmp_path / "tests"
    gtest.write_bytes(b"\x7fELF...--gtest_list_tests...")
    bench = tmp_path / "bench"
    bench.write_bytes(b"\x7fELF...target_rel_se...")

    assert is_gtest_binary(gtest) is True
    assert is_gtest_binary(bench) is False


@pytest.fixture
def fake_binaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "gpu_tests").write_bytes(b"gtest_list_tests")
    (tmp_path / "gpu_bench").write_bytes(b"no tests here")
    monkeypatch.setattr(sanitize_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        sanitize_mod, "list_gtests", lambda path, f: [f"Suite.T{n}" for n in range(25)]
    )
    return tmp_path


@pytest.mark.parametrize("gtest_filter", [None, "", "*", "*.*"])
def test_the_whole_suite_is_never_sanitized(fake_binaries: Path, gtest_filter: str | None) -> None:
    with pytest.raises(ValidationError, match="test binary"):
        run_sanitizer(
            build_dir=fake_binaries,
            root=fake_binaries,
            binary="gpu_tests",
            tool="memcheck",
            gtest_filter=gtest_filter,
            args=[],
        )


def test_a_filter_selecting_too_many_tests_is_refused(fake_binaries: Path) -> None:
    with pytest.raises(ValidationError, match="selects 25 tests, more than 10"):
        run_sanitizer(
            build_dir=fake_binaries,
            root=fake_binaries,
            binary="gpu_tests",
            tool="memcheck",
            gtest_filter="Suite.*",
            args=[],
            max_tests=10,
        )


def test_a_filter_on_a_binary_without_gtest_is_refused(fake_binaries: Path) -> None:
    with pytest.raises(ValidationError, match="not a googletest binary"):
        run_sanitizer(
            build_dir=fake_binaries,
            root=fake_binaries,
            binary="gpu_bench",
            tool="memcheck",
            gtest_filter="Suite.T1",
            args=[],
        )


def _gpu_available() -> bool:
    return bool(shutil.which("nvcc") and shutil.which("compute-sanitizer") and query_gpus())


@pytest.mark.skipif(not _gpu_available(), reason="needs nvcc, compute-sanitizer and a GPU")
def test_a_real_out_of_bounds_write_is_found(tmp_path: Path) -> None:
    source = tmp_path / "oob.cu"
    source.write_text(
        "__global__ void oob(double* y, int n) { y[threadIdx.x + n] = 1.0; }\n"
        "int main() { double* y; cudaMalloc(&y, 64 * 8); oob<<<1, 64>>>(y, 1 << 20);\n"
        "  cudaDeviceSynchronize(); return 0; }\n",
        encoding="utf-8",
    )
    subprocess.run(  # noqa: S603
        ["nvcc", "-arch=sm_70", "-lineinfo", str(source), "-o", str(tmp_path / "oob")],
        check=True,
        capture_output=True,
    )

    report = run_sanitizer(
        build_dir=tmp_path,
        root=tmp_path,
        binary="oob",
        tool="memcheck",
        gtest_filter=None,
        args=[],
        print_limit=5,
        niceness=15,
        lock_file=str(tmp_path / "gpu.lock"),
    )

    assert report.ok is False
    (hit,) = report.findings
    assert hit.kind == "Invalid __global__ write of size 8 bytes"
    assert (hit.kernel, hit.location) == ("oob", "oob.cu:1")
    assert hit.occurrences == 5
    assert report.total_errors is not None and report.total_errors >= 64
    assert report.note is not None and "beyond the print limit" in report.note
