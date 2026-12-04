"""`cpp.affected` (issue #98). The fixtures are quant-modeling#438's own wording:
`pytest_real.txt` is a real run of its script, the others its `report()` and `finish()`
on its ctest fixture and on a failing nvcc build."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from corelib.errors import NotFoundError, TimeoutError_, ValidationError
from cppdev.affected import parse_summary, run_affected

FIXTURES = Path(__file__).parent / "fixtures" / "affected"


def _parse(name: str):  # type: ignore[no-untyped-def]
    return parse_summary((FIXTURES / name).read_text(encoding="utf-8"))


def test_a_passing_run_is_a_few_lines_of_data() -> None:
    parsed = _parse("passing.txt")

    assert (parsed.changed_files, parsed.build_dir, parsed.level) == (1, "build-cuda", "1")
    assert parsed.selection == [
        "CPU: 1 test file(s), 1 suite(s): tests/testThreadPool.cpp",
        "GPU: no GPU test depends on the change",
    ]
    build, cpu = parsed.steps
    assert (build.summary, build.duration_s, build.failures) == ("ok, 2 step(s)", 12, [])
    assert (cpu.name, cpu.passed, cpu.failed, cpu.skipped) == ("CPU suites", 3, 0, None)
    assert parsed.log == "build-cuda/test-runs/20261204-173200.log"
    assert parsed.result == "all passed"


def test_each_failed_test_keeps_its_whole_output_under_its_step() -> None:
    parsed = _parse("pr_failures.txt")

    names = [s.name for s in parsed.steps]
    assert names == [
        "build (quantModeling_tests quantModeling_gpu_tests)",
        "CPU suite (all)",
        "GPU suite (all)",
        "pytest (all)",
    ]
    _, cpu, gpu, pytest_step = parsed.steps
    assert (cpu.passed, cpu.failed, cpu.skipped, cpu.exit_code) == (12, 1, 3, 8)
    assert "ctest counted 1526" in cpu.summary
    assert cpu.duration_s == 94
    (failure,) = cpu.failures
    assert failure.test == "Mlmc.MilsteinBeforeTheDatesKeepsTheClosedFormsAndLiftsBeta"
    assert failure.output.startswith("Note: Google Test filter")
    assert "/repo/tests/testMlmc.cpp:458: Failure" in failure.output
    assert "\n\n" in failure.output  # gtest's blank lines survive
    assert failure.output.endswith(" 1 FAILED TEST")  # gtest's last line: nothing cut
    (crash,) = gpu.failures
    assert (crash.title, crash.test) == (
        "FAILED GpuRisksTest.DualStats32 (SEGFAULT)",
        "GpuRisksTest.DualStats32",
    )
    assert "out of memory" in crash.output
    assert gpu.duration_s == 29 * 60
    assert (pytest_step.passed, pytest_step.failures) == (431, [])
    assert parsed.result == "FAILED (CPU suite (all), GPU suite (all)), exit 8"


def test_a_failed_build_keeps_the_ninja_command_and_every_compiler_message() -> None:
    (build,) = _parse("build_failed.txt").steps

    assert build.summary == "1 command(s) failed" and build.exit_code == 1
    assert build.failed is None  # "1 command(s) failed" is not a test count
    (failure,) = build.failures
    assert failure.title == "FAILED: [code=1] CMakeFiles/quantModeling.dir/src/gpu/script.cu.o "
    assert failure.test is None
    assert 'identifier "undefined_helper" is undefined' in failure.output
    assert failure.output.endswith(
        '1 error detected in the compilation of "/repo/src/gpu/script.cu".'
    )


def test_pytest_titles_and_their_shared_detail_are_told_apart() -> None:
    """The script prints pytest's failures as titles, then one detail block for all."""
    (step,) = _parse("pytest_real.txt").steps

    title, detail = step.failures
    assert title.test == "scripts/tests/test_zz_cppdev_demo.py::test_fails_with_detail"
    assert title.output == ""
    assert detail.title is None
    assert detail.output.startswith("=" * 35 + " FAILURES ")
    assert "E       assert 0.123456789012345 == 0.123456789012346" in detail.output


def test_two_pytest_failures_share_one_detail_block() -> None:
    text = (
        "== pytest: 0 passed, 2 failed, exit 1, 2 s\n"
        "   FAILED t.py::a - assert 1 == 2\n"
        "   FAILED t.py::b\n"
        "     ============ FAILURES ============\n"
        "     ____ a ____\n"
        "     E   assert 1 == 2\n"
        "result: FAILED (pytest), exit 1\n"
    )

    (step,) = parse_summary(text).steps

    assert [(f.test, f.output) for f in step.failures[:2]] == [("t.py::a", ""), ("t.py::b", "")]
    assert step.failures[2].output.endswith("E   assert 1 == 2")


# --- the run, on a stand-in for the project's script -------------------------------------

_FAKE = """import json, os, sys, time
from pathlib import Path
root = Path(__file__).resolve().parent.parent
(root / "argv.json").write_text(json.dumps(sys.argv[1:]))
knobs = json.loads((root / "knobs.json").read_text())
lock = knobs.get("lock")
if lock:
    print("lock holder:", Path(lock).read_text())
time.sleep(knobs.get("sleep", 0))
sys.stdout.write(Path(knobs["print"]).read_text())
sys.exit(knobs.get("exit", 0))
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "test_affected.py").write_text(_FAKE, encoding="utf-8")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").symlink_to(sys.executable)
    (tmp_path / "build-cuda").mkdir()
    return tmp_path


def _knobs(root: Path, **knobs: object) -> None:
    (root / "knobs.json").write_text(json.dumps(knobs), encoding="utf-8")


def test_the_arguments_reach_the_script_and_the_report_is_its_summary(project: Path) -> None:
    _knobs(project, print=str(FIXTURES / "pr_failures.txt"), exit=8, lock=str(project / "gpu.lock"))

    report = run_affected(
        root=project,
        pr=True,
        base="origin/dev",
        build_dir="build-cuda",
        jobs=16,
        niceness=15,
        lock_file=str(project / "gpu.lock"),
        timeout_s=60,
    )

    argv = json.loads((project / "argv.json").read_text())
    assert argv == ["--pr", "--base", "origin/dev", "--build-dir", "build-cuda", "--jobs", "16"]
    assert report.ok is False and report.exit_code == 8
    assert (report.level, report.changed_files) == ("2 (--pr)", 3)
    assert report.failed_tests == [
        "Mlmc.MilsteinBeforeTheDatesKeepsTheClosedFormsAndLiftsBeta",
        "GpuRisksTest.DualStats32",
    ]
    assert report.log_path == str(project / "build-cuda/test-runs/20261204-173200.log")
    assert report.selection[0].startswith("lock holder: pid ")  # the run held the GPU lock
    assert "cpp.affected" in report.selection[0]
    assert (report.jobs, report.nice) == (16, 15)


def test_a_passing_run_is_ok(project: Path) -> None:
    _knobs(project, print=str(FIXTURES / "passing.txt"))

    report = run_affected(root=project, files=["tests/testThreadPool.cpp"], timeout_s=60)

    assert json.loads((project / "argv.json").read_text()) == [
        "--files",
        "tests/testThreadPool.cpp",
    ]
    assert report.ok is True and report.failed_tests == [] and report.note is None
    assert len(report.model_dump_json(exclude_defaults=True)) < 2000  # a few hundred tokens


def test_failures_beyond_the_budget_keep_head_and_tail(project: Path, tmp_path: Path) -> None:
    big = "\n".join(f"     line {i} of the failure" for i in range(20_000))
    summary = tmp_path / "big.txt"
    summary.write_text(
        "== GPU suites: 0 passed, 1 failed, exit 8, 5 s\n"
        "   FAILED GpuTest.Big (Failed)\n"
        f"     FIRST LINE\n{big}\n     ASSERTION AT THE END\n"
        "full log: build-cuda/test-runs/x.log\n"
        "result: FAILED (GPU suites), exit 8\n",
        encoding="utf-8",
    )
    _knobs(project, print=str(summary), exit=8)

    report = run_affected(root=project, timeout_s=60, max_failure_output_bytes=8192)

    (failure,) = report.steps[0].failures
    assert failure.output.startswith("FIRST LINE")
    assert failure.output.endswith("ASSERTION AT THE END")
    assert failure.output_omitted_bytes > 400_000
    assert report.note is not None and "log_path has every line" in report.note


def test_a_dry_run_returns_the_plan_and_takes_no_lock(project: Path, tmp_path: Path) -> None:
    plan = tmp_path / "plan.txt"
    plan.write_text(
        "1 changed file(s); build dir build; level 1\n"
        "pytest: scripts/tests/test_x.py\n"
        "== pytest: /repo/.venv/bin/python -m pytest -q scripts/tests/test_x.py\n",
        encoding="utf-8",
    )
    _knobs(project, print=str(plan))

    report = run_affected(
        root=project, dry_run=True, lock_file="/nonexistent/dir/lock", timeout_s=60
    )

    assert report.ok is True
    assert report.plan == ["== pytest: /repo/.venv/bin/python -m pytest -q scripts/tests/test_x.py"]
    assert report.selection == ["pytest: scripts/tests/test_x.py"]
    assert json.loads((project / "argv.json").read_text())[-1] == "--dry-run"


def test_a_script_without_the_compact_summary_keeps_its_output_in_a_log(
    project: Path, tmp_path: Path
) -> None:
    old = tmp_path / "old.txt"
    old.write_text(
        "".join(f"   {i}/9 Test #{i}: T{i} ....   Passed  0.1 sec\n" for i in range(9)) + "boom\n"
    )
    _knobs(project, print=str(old), exit=2)

    report = run_affected(root=project, timeout_s=60)

    assert report.ok is False and report.exit_code == 2
    assert report.unparsed_output is not None and report.unparsed_output.endswith("boom")
    assert report.log_path is not None
    assert Path(report.log_path).is_relative_to(project / "build-cuda" / "cppdev" / "logs")
    assert "Test #8" in Path(report.log_path).read_text(encoding="utf-8")
    assert report.note is not None and "quant-modeling#434" in report.note


def test_a_timeout_points_at_the_scripts_log(project: Path) -> None:
    _knobs(project, print=str(FIXTURES / "passing.txt"), sleep=30)

    with pytest.raises(TimeoutError_, match=r"build-cuda/test-runs/latest\.log"):
        run_affected(root=project, timeout_s=1)


def test_misuse_is_refused(project: Path, tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="not both"):
        run_affected(root=project, files=["a.cpp"], commit_range="HEAD~1..HEAD")
    with pytest.raises(NotFoundError, match="test selection script"):
        run_affected(root=tmp_path / "elsewhere")
