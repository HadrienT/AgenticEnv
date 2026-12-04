from __future__ import annotations

from pathlib import Path

from cppdev.build import build, configure
from cppdev.schemas import BuildRequest, ConfigureRequest, TestRequest
from cppdev.test import run_tests


def test_run_tests_reports_a_passing_ctest_case(cmake_project: Path) -> None:
    build_dir = configure(ConfigureRequest(preset="dev"), root=cmake_project).build_dir
    build(BuildRequest(preset="dev", target="hello"), root=cmake_project)

    report = run_tests(TestRequest(preset="dev"), build_dir=Path(build_dir))

    assert report.ok is True
    assert report.total == 1
    assert report.passed == 1
    assert report.cases[0].name == "hello_runs"
    assert report.cases[0].status == "passed"


def test_run_tests_filter_selects_a_single_test_by_name(cmake_project: Path) -> None:
    build_dir = configure(ConfigureRequest(preset="dev"), root=cmake_project).build_dir
    build(BuildRequest(preset="dev", target="hello"), root=cmake_project)

    request = TestRequest(preset="dev", filter="does_not_exist")
    report = run_tests(request, build_dir=Path(build_dir))

    assert report.total == 0


def test_a_filter_that_matches_nothing_is_not_a_green_run(cmake_project: Path) -> None:
    """Issue #102: `{"ok": true, "total": 0}` read as a pass after a filter typo."""
    build_dir = configure(ConfigureRequest(preset="dev"), root=cmake_project).build_dir
    build(BuildRequest(preset="dev", target="hello"), root=cmake_project)

    report = run_tests(TestRequest(preset="dev", filter="^hello_runz$"), build_dir=Path(build_dir))

    assert report.ok is False
    assert report.total == 0
    assert report.note is not None
    assert "no test matched (-R '^hello_runz$')" in report.note
    assert "-N" in report.note


def test_a_doubled_backslash_in_the_filter_is_pointed_out(cmake_project: Path) -> None:
    build_dir = configure(ConfigureRequest(preset="dev"), root=cmake_project).build_dir

    report = run_tests(
        TestRequest(preset="dev", filter="^hello\\\\_runs"), build_dir=Path(build_dir)
    )

    assert report.ok is False
    assert report.note is not None and "doubled backslash" in report.note
    assert "(-R '^hello\\\\_runs')" in report.note  # shown as given, not re-escaped


def _labelled_project(root: Path) -> Path:
    (root / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(fixture LANGUAGES NONE)\n"
        "enable_testing()\n"
        'add_test(NAME cpu_case COMMAND sh -c "exit 0")\n'
        'add_test(NAME gpu_case COMMAND sh -c "exit 0")\n'
        "set_tests_properties(gpu_case PROPERTIES LABELS gpu)\n",
        encoding="utf-8",
    )
    (root / "CMakePresets.json").write_text(
        '{"version": 3, "configurePresets": [{"name": "dev", "generator": "Unix Makefiles", '
        '"binaryDir": "${sourceDir}/build/dev"}]}',
        encoding="utf-8",
    )
    return Path(configure(ConfigureRequest(preset="dev"), root=root).build_dir)


def test_an_empty_serial_pass_beside_a_non_empty_one_is_fine(tmp_path: Path) -> None:
    build_dir = _labelled_project(tmp_path)

    report = run_tests(
        TestRequest(preset="dev", filter="^cpu_case$"), build_dir=build_dir, serial_labels=["gpu"]
    )

    assert len(report.passes) == 2
    assert sorted(p.total for p in report.passes) == [0, 1]  # the gpu pass selected nothing
    assert report.ok is True and report.note is None


def test_both_passes_empty_is_not_ok(tmp_path: Path) -> None:
    build_dir = _labelled_project(tmp_path)

    report = run_tests(
        TestRequest(preset="dev", filter="^nope$"), build_dir=build_dir, serial_labels=["gpu"]
    )

    assert report.ok is False
    assert [p.total for p in report.passes] == [0, 0]
