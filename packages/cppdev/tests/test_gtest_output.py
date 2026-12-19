"""Issue #105: ctest's JUnit says "Failed"; the assertion is read in the test's output.

`fixtures/gtest_ctest_junit.xml` is the JUnit report ctest wrote for a small googletest 1.18
program with one test per failure shape."""

from __future__ import annotations

from pathlib import Path

import pytest
from cppdev.gtest_output import parse_assertion, parse_output
from cppdev.schemas import AssertionFailure, TestCaseResult
from cppdev.test import _parse_junit

_REPORT = Path(__file__).parent / "fixtures" / "gtest_ctest_junit.xml"


@pytest.fixture(scope="module")
def cases() -> dict[str, TestCaseResult]:
    return {c.name.removeprefix("Shapes."): c for c in _parse_junit(_REPORT)}


def _assertion(cases: dict[str, TestCaseResult], name: str) -> AssertionFailure:
    found = cases[name].assertion
    assert found is not None
    return found


def test_the_issues_equality_with_a_literal_and_a_message(
    cases: dict[str, TestCaseResult],
) -> None:
    assert _assertion(cases, "EqOneLiteral") == AssertionFailure(
        kind="ASSERT_EQ",
        message="Expected equality of these values: capped = 8, 0",
        expected="8",
        actual="0",
        location="shapes_test.cpp:6",
        user_message="a library script's adjoint passes 128 registers again",
    )


@pytest.mark.parametrize(
    ("name", "kind", "expected", "actual", "user_message"),
    [
        ("EqTwoVariables", "ASSERT_EQ", "1", "2", None),
        ("EqStrings", "ASSERT_EQ", r'"one\ntwo\n"', r'"one\nthree\n"', "the texts differ"),
        ("DoubleEq", "ASSERT_EQ", "0.30000000000000004", "0.31", None),
        ("Near", "ASSERT_NEAR", "5.5", "4", "seed 42"),
        ("Less", "ASSERT_LT", "< 3", "5", "gap too wide"),
        ("True", "ASSERT_TRUE", "true", "false", "not ok"),
        (
            "Throws",
            "ASSERT_THROW",
            "(void)0 throws an exception of type std::runtime_error.",
            "it throws nothing.",
            None,
        ),
        ("AddFailure", "FAIL", None, None, "explicit message"),
        ("Uncaught", "EXCEPTION", None, None, None),
    ],
)
def test_every_shape_gives_its_values_and_its_message(
    cases: dict[str, TestCaseResult],
    name: str,
    kind: str,
    expected: str | None,
    actual: str | None,
    user_message: str | None,
) -> None:
    found = _assertion(cases, name)

    assert cases[name].status == "failed"
    assert (found.kind, found.expected, found.actual) == (kind, expected, actual)
    assert found.user_message == user_message
    assert found.message not in ("", "Failed")


def test_near_keeps_its_tolerance_and_gap(cases: dict[str, TestCaseResult]) -> None:
    near = _assertion(cases, "Near")

    assert (near.tolerance, near.delta) == (0.1, 1.5)
    assert near.message == "The difference between p and r is 1.5, which exceeds 0.1, where"


def test_an_uncaught_exception_says_what_was_thrown(cases: dict[str, TestCaseResult]) -> None:
    found = _assertion(cases, "Uncaught")

    assert "bad grid" in found.message and found.location == "unknown file"


def test_the_first_of_several_failures_is_kept_and_the_others_counted(
    cases: dict[str, TestCaseResult],
) -> None:
    found = _assertion(cases, "Several")

    assert (found.expected, found.actual) == ("{ 1, 2 }", "{ 1, 3 }")
    assert found.more_failures == 2


def test_a_test_killed_by_a_signal_is_crashed_not_failed(cases: dict[str, TestCaseResult]) -> None:
    assert cases["Aborts"].status == "crashed"
    found = _assertion(cases, "Aborts")
    assert (found.kind, found.message) == ("crash", "Subprocess aborted")


def test_a_trace_is_not_taken_for_the_message() -> None:
    found = parse_output(
        "a.cpp:1: Failure\nExpected: (3) != (3), actual: 3 vs 3\nGoogle Test trace:\n"
        "a.cpp:1: case 7\n\n[  FAILED  ] A.B (0 ms)\n"
    )

    assert found is not None and found.kind == "ASSERT_NE"
    assert found.user_message is None


def test_output_without_a_gtest_failure_gives_nothing() -> None:
    assert parse_output("boom\n") is None
    assert parse_assertion("boom").kind == "unknown"


def test_a_huge_value_is_cut() -> None:
    found = parse_assertion(
        "Expected equality of these values:\n  v\n    Which is: { " + "1, " * 10_000 + "}\n  w\n"
    )

    assert found.expected is not None and len(found.expected) == 300
