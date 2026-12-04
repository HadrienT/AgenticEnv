from __future__ import annotations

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
    assert report.summary == {"pass": 1, "fail": 1, "warn": 0}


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
    assert report.summary == {"pass": 0, "fail": 1, "warn": 1}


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
