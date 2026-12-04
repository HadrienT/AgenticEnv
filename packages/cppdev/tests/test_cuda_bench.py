"""`cuda.bench` (issue #99): the shipped row patterns against real quant-modeling output,
then the measure / save / compare loop on a fake benchmark (a shell script)."""

from __future__ import annotations

import stat
from pathlib import Path

import cppdev.cuda.bench as bench_mod
import pytest
import yaml
from corelib.config import repo_root
from corelib.errors import NotFoundError
from corelib.errors import ValidationError as CppdevValidationError
from cppdev.config import CppdevConfig, CudaBenchRow, CudaBenchSpec
from cppdev.cuda.bench import compare_dumps, compare_values, parse_bench_output, run_benches
from cppdev.cuda.schemas import BenchReport, GpuStatus
from pydantic import ValidationError

FIXTURES = Path(__file__).parent / "fixtures" / "bench"


def _specs() -> dict[str, CudaBenchSpec]:
    path = repo_root() / "configs" / "cppdev.yaml"
    config = CppdevConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    return config.cuda.bench.benches


def _parsed(name: str) -> bench_mod.Measurement:
    return parse_bench_output(
        (FIXTURES / f"{name}.txt").read_text(encoding="utf-8"), _specs()[name]
    )


def test_every_shipped_bench_has_a_real_output_fixture() -> None:
    assert set(_specs()) == {p.stem for p in FIXTURES.glob("*.txt")}


def test_time_to_error_bench_rows() -> None:
    m = _parsed("qm_gpu_bench")

    assert m.times == {
        "CPU 1 thread: time": 8181.0,
        "CPU 8 threads: time": 1170.0,
        "1 x Tesla V100: time": 26.0,
    }
    assert m.values["1 x Tesla V100: price"] == "9.226547"
    assert m.values["GPU vs CPU: gap"] == "0.00e+00"


def test_script_jit_bench_rows_keep_all_seventeen_digits() -> None:
    m = _parsed("qm_script_jit_bench")

    assert len(m.times) == 10  # 5 cases x interpreter, compiled
    assert m.times["barrier_bs: compiled"] == pytest.approx(4.13)
    assert m.values["barrier_lv: npv"] == "4.1358530633541299"


def test_variance_reduction_bench_reads_every_row() -> None:
    m = _parsed("qm_gpu_vr_bench")

    assert len(m.times) == 72
    assert len(m.values) == 144
    assert all(name.count("/") == 2 for name in m.times)


def test_risk_bench_reads_the_gpu_time_and_the_risk_count() -> None:
    m = _parsed("qm_gpu_risk_bench")

    assert len(m.times) == 14
    assert all(name.endswith(": gpu_ms") for name in m.times)
    assert all(v.isdigit() for v in m.values.values())


def test_exposure_bench_reads_each_section() -> None:
    m = _parsed("qm_gpu_exposure_bench")

    cases = {name.split(": ")[0] for name in [*m.times, *m.values]}
    assert "paths for the target error" in cases
    assert "CVA, 17 digits" in cases
    assert "contributions, card" in cases and "contributions, host" in cases
    assert {"dynamic IM, host", "dynamic IM, card"} <= cases
    assert any(c.startswith("large run, ") for c in cases)
    assert sum(1 for c in cases if c.startswith("trade ")) >= 5


def test_a_row_name_printed_twice_is_numbered() -> None:
    spec = CudaBenchSpec(rows=[CudaBenchRow(pattern=r"^x (?P<v>\d+)$", case="x", values=["v"])])

    assert parse_bench_output("x 1\nx 2\nx 3\n", spec).values == {
        "x: v": "1",
        "x: v #2": "2",
        "x: v #3": "3",
    }


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ({"pattern": "(", "case": "c", "values": ["v"]}, "invalid bench pattern"),
        ({"pattern": r"(?P<v>\d)", "case": "{nope}", "values": ["v"]}, "no group"),
        ({"pattern": r"(?P<v>\d)", "case": "c", "times": {"t": "ms"}}, "no group"),
        ({"pattern": r"(?P<v>\d)", "case": "c"}, "measures nothing"),
        ({"pattern": r"(?P<v>\d)", "case": "c", "times": {"v": "min"}}, "Input should be"),
    ],
)
def test_a_bad_row_is_rejected_at_load(row: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CudaBenchRow.model_validate(row)


def test_values_compare_exactly_by_default_and_within_a_tolerance() -> None:
    now = {"a": "1.0000000000000002", "b": "2.0", "c": "x", "new": "1"}
    reference = {"a": "1.0", "b": "2.0", "c": "y"}

    assert [c.name for c in compare_values(now, reference, 0.0)] == ["a", "c"]
    assert [c.name for c in compare_values(now, reference, 1e-12)] == ["c"]


def test_dumps_count_the_numbers_that_moved() -> None:
    reference = {"vega.txt": ["1.5", "2.5", "3.5"], "rho.txt": ["1"]}
    now = {"vega.txt": ["1.5", "2.6", "3.5"], "rho.txt": ["1", "2"]}

    vega, rho = sorted(compare_dumps(now, reference, 0.0), key=lambda c: c.file, reverse=True)

    assert (vega.file, vega.changed, vega.values) == ("vega.txt", 1, 3)
    assert vega.max_rel_diff == pytest.approx(0.1 / 2.6)
    assert (rho.file, rho.max_rel_diff) == ("rho.txt", None)  # a different count of numbers


# --- the loop, on a fake benchmark ------------------------------------------------------

_FAKE_BENCH = """#!/bin/sh
d=$(dirname "$0")
. "$d/knobs"
n=$(cat "$d/count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$d/count"
if [ -n "$FAIL" ]; then echo "CUDA error: $FAIL" >&2; exit 3; fi
if [ -n "$GARBAGE" ]; then echo "a new output format"; exit 0; fi
npv=$NPV; if [ -n "$DRIFT" ]; then npv="$NPV$n"; fi
echo "case            paths   interp (ms) compiled (ms)  speedup  compile ms  npv rel gap"
echo "barrier_bs    2261592   $TIME   4.13    3.58x   1052   0.0e+00  (npv $npv, se 0.0036)"
if [ -z "$DROP" ]; then
  echo "asian_bs      1163724   31.87  10.64    2.99x   1068   0.0e+00  (npv 5.3173, se 0.0052)"
fi
if [ -n "$QM_DUMP" ]; then printf '%s\\n' 1.5 "$VEGA" > "$QM_DUMP/vega.txt"; fi
echo "args: $*"
"""

_KNOBS = {"TIME": "14.77", "NPV": "3.659455999858698", "VEGA": "2.5"}


def _knobs(build: Path, **changes: str) -> None:
    knobs = {**_KNOBS, **changes}
    (build / "knobs").write_text("".join(f"{k}='{v}'\n" for k, v in knobs.items()))


@pytest.fixture
def build(tmp_path: Path) -> Path:
    bench = tmp_path / "fake_bench"
    bench.write_text(_FAKE_BENCH, encoding="utf-8")
    bench.chmod(bench.stat().st_mode | stat.S_IXUSR)
    _knobs(tmp_path)
    return tmp_path


@pytest.fixture
def gpus(monkeypatch: pytest.MonkeyPatch) -> list[GpuStatus]:
    idle = [GpuStatus(index=i, name="Tesla V100-PCIE-32GB", utilization_pct=0.0) for i in (0, 1)]
    monkeypatch.setattr(bench_mod, "sample_gpus", lambda: idle)
    return idle


def _bench(build: Path, **overrides: object) -> BenchReport:
    jit = _specs()["qm_script_jit_bench"]
    spec = CudaBenchSpec(args=["--fast"], rows=jit.rows, dump_env="QM_DUMP")
    kwargs: dict[str, object] = {
        "build_dir": build,
        "specs": {"fake_bench": spec},
        "benches": None,
        "args": None,
        "repeat": 1,
        "threshold_pct": 5.0,
        "value_rel_tolerance": 0.0,
        "busy_threshold_pct": 10.0,
        "allow_busy": False,
        "compare_to": None,
        "save_as": None,
        "state_dir": "cppdev",
        "timeout_s": 60,
        "niceness": 15,
        "lock_file": str(build / "gpu.lock"),
        "lock_wait_s": 5,
    }
    return run_benches(**{**kwargs, **overrides})  # type: ignore[arg-type]


def test_a_run_is_saved_then_an_identical_one_compares_clean(
    build: Path, gpus: list[GpuStatus]
) -> None:
    saved = _bench(build, save_as="before", repeat=3)

    assert saved.ok is True and saved.saved_as == "before"
    (run,) = saved.runs
    assert run.args == ["--fast"]
    assert run.measurements == 8  # 2 cases x (2 times + 2 values)
    assert saved.gpus == gpus
    assert (build / "cppdev" / "references" / "bench" / "before.json").is_file()

    again = _bench(build, compare_to="before")

    assert again.ok is True
    (run,) = again.runs
    assert run.values_compared == 4
    barrier = next(t for t in run.times if t.name == "barrier_bs: interpreter")
    assert (barrier.reference_ms, barrier.change_pct, barrier.regression) == (14.77, 0.0, False)


def test_a_slower_kernel_is_a_regression(build: Path, gpus: list[GpuStatus]) -> None:
    _bench(build, save_as="before")
    _knobs(build, TIME="16.00")

    report = _bench(build, compare_to="before")

    assert report.ok is False and report.regressions == 1
    slow = next(t for t in report.runs[0].times if t.regression)
    assert slow.name == "barrier_bs: interpreter" and slow.change_pct == pytest.approx(8.33)


def test_a_result_that_moves_fails_the_run_even_when_faster(
    build: Path, gpus: list[GpuStatus]
) -> None:
    _bench(build, save_as="before")
    _knobs(build, TIME="10.00", NPV="3.659455999858699", VEGA="2.5000001")

    report = _bench(build, compare_to="before")

    assert report.ok is False and report.regressions == 0
    assert report.values_moved == 2
    (run,) = report.runs
    (npv,) = run.value_changes
    assert (npv.name, npv.reference, npv.now) == (
        "barrier_bs: npv",
        "3.659455999858698",
        "3.659455999858699",
    )
    (vega,) = run.dump_changes
    assert (vega.file, vega.changed) == ("vega.txt", 1)


def test_results_that_differ_between_repeats_are_nondeterministic(
    build: Path, gpus: list[GpuStatus]
) -> None:
    _knobs(build, DRIFT="1")

    report = _bench(build, repeat=2)

    assert report.ok is False
    assert report.runs[0].nondeterministic == ["barrier_bs: npv"]


def test_a_measurement_the_reference_had_and_this_run_lacks(
    build: Path, gpus: list[GpuStatus]
) -> None:
    _bench(build, save_as="before")
    _knobs(build, DROP="1")

    report = _bench(build, compare_to="before")

    assert report.ok is False
    assert "asian_bs: compiled" in report.runs[0].missing


def test_other_args_than_the_reference_are_reported(build: Path, gpus: list[GpuStatus]) -> None:
    _bench(build, save_as="before")

    report = _bench(build, compare_to="before", benches=["fake_bench"], args=["--slow"])

    assert report.ok is False
    assert report.runs[0].error is not None and "['--fast']" in report.runs[0].error


def test_a_busy_gpu_stops_before_any_timing(build: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    busy = [GpuStatus(index=0, name="V100", utilization_pct=93.0)]
    samplings: list[int] = []

    def sample() -> list[GpuStatus]:
        samplings.append(1)
        return busy

    monkeypatch.setattr(bench_mod, "sample_gpus", sample)
    monkeypatch.setattr(bench_mod, "_SETTLE_S", 0.0)

    report = _bench(build, save_as="never")

    assert report.ok is False
    assert report.busy_gpus == [0] and report.runs == []
    assert report.note is not None and "busy above 10.0%" in report.note
    assert not (build / "count").exists()  # the benchmark never ran
    assert not (build / "cppdev").exists()  # nothing saved
    assert len(samplings) == 4  # refused once the load lasted through 3 more samplings

    forced = _bench(build, allow_busy=True)
    assert forced.ok is True and forced.busy_gpus == [0]


def test_an_output_no_row_matches_is_an_error_not_an_empty_success(
    build: Path, gpus: list[GpuStatus]
) -> None:
    _knobs(build, GARBAGE="1")

    report = _bench(build)

    assert report.ok is False
    error = report.runs[0].error
    assert (
        error is not None and "no output line matched" in error and "a new output format" in error
    )


def test_a_crash_reports_the_exit_code_and_the_output(build: Path, gpus: list[GpuStatus]) -> None:
    _knobs(build, FAIL="an illegal memory access was encountered")

    report = _bench(build)

    (run,) = report.runs
    assert run.exit_code == 3
    assert run.error is not None and "illegal memory access" in run.error


def test_misuse_is_refused_before_anything_runs(build: Path, gpus: list[GpuStatus]) -> None:
    with pytest.raises(CppdevValidationError, match="unknown benchmark"):
        _bench(build, benches=["qm_nothing"])
    with pytest.raises(CppdevValidationError, match="repeat"):
        _bench(build, repeat=0)
    with pytest.raises(NotFoundError, match="no saved reference 'never-saved'"):
        _bench(build, compare_to="never-saved")
    (build / "fake_bench").unlink()
    with pytest.raises(NotFoundError, match="not built"):
        _bench(build)


def test_the_load_left_by_the_previous_bench_is_waited_out(
    build: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen on the dev host: right after qm_gpu_vr_bench, nvidia-smi still reported GPU 0
    above the threshold and the next benchmark was refused."""
    readings = iter([40.0, 12.0, 0.0])
    monkeypatch.setattr(
        bench_mod,
        "sample_gpus",
        lambda: [GpuStatus(index=0, name="V100", utilization_pct=next(readings, 0.0))],
    )
    monkeypatch.setattr(bench_mod, "_SETTLE_S", 0.0)

    report = _bench(build)

    assert report.ok is True
    assert report.busy_gpus == []
