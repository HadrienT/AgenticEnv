"""`cuda.profile` (nsys) and `cuda.kernel_metrics` (ncu), issue #99. The fixtures are real
nsys 2023.4 `stats --format csv` files and a real ncu 2024.1 details page of `work<1000>`
in the program below; the end-to-end runs need the toolkit and a GPU."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from corelib.errors import NotFoundError
from cppdev.cuda.gpu import query_gpus
from cppdev.cuda.profiling import (
    kernel_metrics,
    profile_timeline,
    summarise_ncu_csv,
    summarise_nsys_stats,
)
from cppdev.cuda.schemas import RuleFinding
from cppdev.errors import ToolRunError

FIXTURES = Path(__file__).parent / "fixtures" / "cuda"

_PROGRAM = """
template <int N> __global__ void work(double* y) {
  double s = 0;
  for (int i = 0; i < N; ++i) s += sin(s + i);
  y[blockIdx.x * blockDim.x + threadIdx.x] = s;
}
int main() {
  double* y; cudaMalloc(&y, (1 << 18) * sizeof(double));
  for (int r = 0; r < 6; ++r) { work<1000><<<1024, 256>>>(y); work<100><<<1024, 256>>>(y); }
  static double h[1 << 18]; cudaMemcpy(h, y, sizeof h, cudaMemcpyDeviceToHost);
  return 0;
}
"""


def test_nsys_stats_give_kernels_transfers_and_api_calls() -> None:
    total, distinct, top, transfers, api = summarise_nsys_stats(FIXTURES / "stats", top_kernels=1)

    assert distinct == 2
    assert total == pytest.approx((881432 + 23073) / 1e6)
    (first,) = top  # top_kernels=1
    assert (first.name, first.instances, first.pct) == ("work<(int)1000>", 6, 97.4)
    assert first.avg_us == pytest.approx(146.9053)
    (d2h,) = transfers
    assert (d2h.operation, d2h.count, d2h.total_mb) == ("memcpy Device-to-Host", 1, 16.777)
    assert d2h.total_ms == pytest.approx(12.591928)
    assert [a.name for a in api][:2] == ["cudaMalloc", "cudaMemcpy"]
    assert len(api) == 4


def test_missing_stats_files_mean_no_kernel(tmp_path: Path) -> None:
    assert summarise_nsys_stats(tmp_path / "none", top_kernels=5) == (0, 0, [], [], [])


def test_ncu_details_give_throughput_occupancy_and_the_limiter() -> None:
    fields = summarise_ncu_csv((FIXTURES / "ncu_details.csv").read_text(encoding="utf-8"))

    assert fields["kernel"] == "void work<(int)1000>(double *)"
    assert (fields["block_size"], fields["grid_size"]) == ("(256, 1, 1)", "(1024, 1, 1)")
    assert fields["duration_us"] == pytest.approx(147.712)
    assert fields["sm_throughput_pct"] == 97.23
    assert fields["memory_throughput_pct"] == 0.61
    assert fields["bound"] == "compute"
    assert (fields["theoretical_occupancy_pct"], fields["achieved_occupancy_pct"]) == (100, 77.45)
    assert fields["registers_per_thread"] == 16
    assert fields["occupancy_limiter"] == "warps"  # 8 blocks, before registers' 16


def test_ncu_rules_are_sorted_by_gain_and_unavailable_metrics_dropped() -> None:
    fields = summarise_ncu_csv((FIXTURES / "ncu_details.csv").read_text(encoding="utf-8"))

    findings = fields["findings"]
    assert isinstance(findings, list)
    assert [(f.rule, f.estimated_speedup_pct) for f in findings] == [
        ("CPIStall", 79.1),
        ("LaunchConfiguration", 50.0),
        ("AchievedOccupancy", 22.55),
    ]
    assert all(isinstance(f, RuleFinding) and f.severity == "OPT" for f in findings)


def test_low_throughput_on_both_sides_is_latency_bound() -> None:
    header = '"Kernel Name","Section Name","Metric Name","Metric Unit","Metric Value"\n'
    rows = "".join(
        f'"k","GPU Speed Of Light Throughput","{m}","%","{v}"\n'
        for m, v in (("Compute (SM) Throughput", "12.5"), ("Memory Throughput", "40.1"))
    )

    assert summarise_ncu_csv(header + rows)["bound"] == "latency"
    assert summarise_ncu_csv("") == {}


def test_a_binary_that_was_not_built_is_named(tmp_path: Path) -> None:
    if shutil.which("nsys") is None:
        pytest.skip("nsys not installed")
    with pytest.raises(NotFoundError, match="build it first"):
        profile_timeline(build_dir=tmp_path, binary="missing", args=[])


def _gpu_available(*tools: str) -> bool:
    return all(shutil.which(t) for t in ("nvcc", *tools)) and bool(query_gpus())


@pytest.fixture(scope="module")
def program(tmp_path_factory: pytest.TempPathFactory) -> Path:
    build = tmp_path_factory.mktemp("prof")
    (build / "prof.cu").write_text(_PROGRAM, encoding="utf-8")
    subprocess.run(  # noqa: S603
        ["nvcc", "-arch=sm_70", "-lineinfo", "prof.cu", "-o", "prof"],  # noqa: S607
        cwd=build,
        check=True,
        capture_output=True,
    )
    return build


@pytest.mark.skipif(not _gpu_available("nsys"), reason="needs nvcc, nsys and a GPU")
def test_a_real_timeline(program: Path) -> None:
    report = profile_timeline(
        build_dir=program,
        binary="prof",
        args=[],
        top_kernels=5,
        qdstrm_importer="/usr/lib/nsight-systems/host-linux-x64/QdstrmImporter",
        niceness=15,
        lock_file=str(program / "gpu.lock"),
    )

    assert report.ok is True and report.exit_code == 0
    assert [(k.name, k.instances) for k in report.top_kernels] == [
        ("work<(int)1000>", 6),
        ("work<(int)100>", 6),
    ]
    assert report.transfers[0].operation == "memcpy Device-to-Host"
    assert Path(report.report_path).is_file()
    assert Path(report.report_path).is_relative_to(program / "cppdev" / "reports")


@pytest.mark.skipif(not _gpu_available("ncu"), reason="needs nvcc, ncu and a GPU")
def test_real_metrics_of_one_kernel(program: Path) -> None:
    report = kernel_metrics(
        build_dir=program,
        binary="prof",
        args=[],
        kernel=r"work<\(int\)1000>",
        launch_skip=2,
        sections=["SpeedOfLight", "Occupancy", "LaunchStats"],
        niceness=15,
        lock_file=str(program / "gpu.lock"),
    )

    assert report.ok is True
    assert report.kernel == "work<(int)1000>"  # the same name cuda.profile lists
    assert report.launch_skip == 2
    assert report.bound == "compute"
    assert report.duration_us is not None and report.duration_us > 0
    assert report.registers_per_thread is not None
    assert Path(report.report_path).is_file()


@pytest.mark.skipif(not _gpu_available("ncu"), reason="needs nvcc, ncu and a GPU")
def test_a_kernel_regex_without_the_template_cast_explains_the_naming(program: Path) -> None:
    with pytest.raises(ToolRunError, match=r"demangled names with template arguments"):
        kernel_metrics(
            build_dir=program,
            binary="prof",
            args=[],
            kernel="work<1000>",
            launch_skip=0,
            sections=["SpeedOfLight"],
            lock_file=str(program / "gpu.lock"),
        )
