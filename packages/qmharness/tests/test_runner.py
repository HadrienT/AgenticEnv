from __future__ import annotations

import pytest
from qmharness.errors import EngineFailureError, EngineTimeoutError
from qmharness.runner import run
from qmharness.schemas import BuildFingerprint, CaseSpec, EngineOutcome


def _fingerprint() -> BuildFingerprint:
    return BuildFingerprint(
        commit="abc1234",
        build_preset="release",
        compiler="/usr/bin/c++",
        compiler_version="13.2.0",
        optimization="Release",
        module_path="/tmp/quantmodeling.so",
        module_sha256="0" * 64,
    )


def test_run_filters_cases_by_mode(fake_client) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=9.4134)
    cases = [
        CaseSpec(
            id="golden_1",
            family="golden",
            instrument="X",
            model="m",
            method="me",
            engine="e",
            expected={"price": 9.4134},
            tolerance={"abs": 1e-6},
        ),
        CaseSpec(
            id="greeks_1",
            family="greeks",
            instrument="X",
            model="m",
            method="me",
            engine="e",
            family_params={"methods": ["a", "b"]},
        ),
    ]
    report = run(cases, mode="quick", client=fake_client, fingerprint=_fingerprint())
    assert [r.case_id for r in report.results] == ["golden_1"]
    assert report.summary["pass"] == 1
    assert report.summary["fail"] == 0


def test_run_aggregates_pass_fail_counts(fake_client) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=0.0)
    cases = [
        CaseSpec(
            id="ok",
            family="golden",
            instrument="X",
            model="m",
            method="me",
            engine="e",
            expected={"price": 0.0},
            tolerance={"abs": 1e-6},
        ),
        CaseSpec(
            id="bad",
            family="golden",
            instrument="X",
            model="m",
            method="me",
            engine="e",
            expected={"price": 100.0},
            tolerance={"abs": 1e-6},
        ),
    ]
    report = run(cases, mode="quick", client=fake_client, fingerprint=_fingerprint())
    assert report.summary == {"pass": 1, "fail": 1, "warn": 0, "timeout": 0}


def test_run_sets_duration_and_fingerprint(fake_client) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=1.0)
    cases = [
        CaseSpec(
            id="ok",
            family="golden",
            instrument="X",
            model="m",
            method="me",
            engine="e",
            expected={"price": 1.0},
            tolerance={"abs": 1e-6},
        ),
    ]
    fingerprint = _fingerprint()
    report = run(cases, mode="quick", client=fake_client, fingerprint=fingerprint)
    assert report.fingerprint == fingerprint
    assert report.results[0].duration_ms >= 0


def _golden(case_id: str, known_issue: str | None) -> CaseSpec:
    return CaseSpec(
        id=case_id,
        family="golden",
        instrument="X",
        model="m",
        method="me",
        engine="e",
        expected={"price": 1.0},
        tolerance={"abs": 1e-6},
        known_issue=known_issue,
    )


def test_a_known_issue_turns_its_failure_into_a_warning_that_names_it(fake_client) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=2.0)
    cases = [_golden("known", "https://example.test/410"), _golden("new", None)]

    report = run(cases, mode="quick", client=fake_client, fingerprint=_fingerprint())

    assert [r.verdict for r in report.results] == ["warn", "fail"]
    assert report.results[0].message.startswith("known issue https://example.test/410: price 2")
    assert report.summary == {"pass": 0, "fail": 1, "warn": 1, "timeout": 0}


def test_a_known_issue_that_passes_asks_for_its_marker_to_go(fake_client) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=1.0)

    report = run(
        [_golden("known", "https://example.test/410")],
        mode="quick",
        client=fake_client,
        fingerprint=_fingerprint(),
    )

    assert report.results[0].verdict == "warn"
    assert "drop `known_issue`" in report.results[0].message


def test_a_standard_case_waits_for_standard_mode(fake_client) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=1.0)
    slow = _golden("slow", None).model_copy(update={"mode": "standard"})
    cases = [_golden("fast", None), slow]

    quick = run(cases, mode="quick", client=fake_client, fingerprint=_fingerprint())
    standard = run(cases, mode="standard", client=fake_client, fingerprint=_fingerprint())

    assert [r.case_id for r in quick.results] == ["fast"]
    assert [r.case_id for r in standard.results] == ["fast", "slow"]


def test_a_timeout_a_crash_and_a_wrong_price_are_told_apart(fake_client) -> None:
    """Issue #114: both counted as one kind of failure."""

    def price(case: CaseSpec) -> EngineOutcome:
        if case.id == "slow":
            raise EngineTimeoutError("quantmodeling call timed out after 120s", details={})
        if case.id == "crash":
            raise EngineFailureError("quantmodeling crashed (exit code -11)", details={})
        return EngineOutcome(price=2.0 if case.id == "wrong" else 1.0)

    fake_client.price_fn = price
    cases = [_golden(name, None) for name in ("ok", "wrong", "slow", "crash")]

    report = run(cases, mode="quick", client=fake_client, fingerprint=_fingerprint())

    assert [(r.verdict, r.cause) for r in report.results] == [
        ("pass", None),
        ("fail", "check"),
        ("fail", "timeout"),
        ("fail", "engine"),
    ]
    assert report.summary == {"pass": 1, "fail": 3, "warn": 0, "timeout": 1}


@pytest.mark.parametrize(
    ("case_timeout_s", "run_timeout_s", "load_factor", "budget_s"),
    [
        (None, 120.0, 2.0, 120.0),  # the run's own, which its caller already scaled
        (300.0, 120.0, 1.0, 300.0),
        (300.0, 120.0, 2.0, 600.0),  # the case's grows with the load
        (300.0, 1800.0, 1.0, 1800.0),  # never lowers a run's (the MCP tool's)
    ],
)
def test_a_case_can_ask_for_more_time_than_the_run_gives(
    fake_client,
    case_timeout_s: float | None,
    run_timeout_s: float,
    load_factor: float,
    budget_s: float,
) -> None:
    case = _golden("slow", None).model_copy(update={"timeout_s": case_timeout_s})

    run(
        [case],
        mode="quick",
        client=fake_client,
        fingerprint=_fingerprint(),
        timeout_s=run_timeout_s,
        scale_timeout=lambda seconds: seconds * load_factor,
    )

    assert fake_client.price_timeouts == [budget_s]
