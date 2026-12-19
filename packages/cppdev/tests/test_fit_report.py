"""Issue #105: what `cpp.test` returns carries the failures' output and still fits in an
MCP result; a real ctest run (shell-script tests) checks the whole chain."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from cppdev.schemas import AssertionFailure, TestCaseResult, TestReport, TestRequest
from cppdev.test import fit_report, run_tests

_MCP_LIMIT = 262_144  # configs/mcp/cppdev.yaml, max_result_bytes
_SUITE = 1_900  # quant-modeling's CPU suite


def _report(failed: int, *, output: str = "") -> TestReport:
    cases = [
        TestCaseResult(
            name=f"SomeRatherLongSuiteName.DoesWhatItsNameSaysAtSomeLength{i}",
            status="failed" if i >= _SUITE - failed else "passed",
            duration_ms=12,
            assertion=AssertionFailure(
                kind="ASSERT_EQ", message="m" * 150, expected="1", actual="2", location="f.cpp:1"
            )
            if i >= _SUITE - failed
            else None,
        )
        for i in range(_SUITE)
    ]
    return TestReport(
        ok=failed == 0, total=_SUITE, passed=_SUITE - failed, failed=failed, skipped=0,
        crashed=0, duration_ms=1, cases=cases,
        failure_outputs={c.name: output for c in cases if c.status == "failed"},
    )  # fmt: skip


def _fit(report: TestReport, build_dir: Path) -> TestReport:
    return fit_report(
        report,
        build_dir=build_dir,
        state_dir="cppdev",
        max_failure_output_bytes=131_072,
        max_listed_cases=200,
    )


@pytest.mark.parametrize("failed", [0, 1, 300, _SUITE])
def test_a_whole_suites_result_fits_whatever_failed(tmp_path: Path, failed: int) -> None:
    fitted = _fit(_report(failed, output="line of output\n" * 2_000), tmp_path)

    assert len(json.dumps(fitted.model_dump(mode="json")).encode()) < _MCP_LIMIT
    assert (fitted.total, fitted.failed) == (_SUITE, failed)
    listed = [c for c in fitted.cases if c.status == "failed"]
    assert len(listed) == min(failed, 200)  # the last of the suite, yet listed first
    assert fitted.note is not None and f"200 of {_SUITE} tests" in fitted.note
    assert (fitted.log_path is None) == (failed == 0)


def test_a_small_failure_is_whole_inline_and_in_the_log(tmp_path: Path) -> None:
    report = _report(1, output="Which is: 8\n")

    fitted = _fit(report, tmp_path)

    ((name, output),) = fitted.failure_outputs.items()
    assert output == "Which is: 8\n"
    assert fitted.log_path is not None
    log = Path(fitted.log_path).read_text(encoding="utf-8")
    assert f"===== {name} (failed)" in log and "Which is: 8" in log


@pytest.mark.skipif(shutil.which("ctest") is None, reason="needs ctest")
def test_a_real_ctest_run_returns_the_assertion_and_the_output(tmp_path: Path) -> None:
    (tmp_path / "CMakeCache.txt").write_text("", encoding="utf-8")
    failure = tmp_path / "fails.sh"
    failure.write_text(
        "cat <<'END'\nrisks.cpp:9: Failure\nExpected equality of these values:\n  capped\n"
        "    Which is: 8\n  0\npasses 128 registers again\n\nEND\nexit 1\n",
        encoding="utf-8",
    )
    (tmp_path / "CTestTestfile.cmake").write_text(
        f'add_test(fails "sh" "{failure}")\n'
        'add_test(dies "sh" "-c" "kill -SEGV $$")\n'
        'add_test(hangs "sleep" "20")\n'
        "set_tests_properties(hangs PROPERTIES TIMEOUT 1)\n",
        encoding="utf-8",
    )

    report = _fit(run_tests(TestRequest(jobs=3), build_dir=tmp_path, failure_output=True), tmp_path)

    assert (report.failed, report.crashed) == (2, 1)
    by_name = {c.name: c.assertion for c in report.cases}
    assert by_name["fails"] is not None and by_name["fails"].kind == "ASSERT_EQ"
    assert by_name["fails"].user_message == "passes 128 registers again"
    assert by_name["dies"] is not None and by_name["dies"].kind == "crash"
    assert by_name["hangs"] is not None and by_name["hangs"].kind == "timeout"
    assert "Which is: 8" in report.failure_outputs["fails"]
