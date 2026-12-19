"""Orchestrates one `qm.run` invocation over the check families enabled for a mode
(WP09 §4)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from time import perf_counter

from corelib.ids import new_id

from qmharness.checks import convergence, cross_engine, golden, greeks, invariants, statistics
from qmharness.driver import QuantModelingClient
from qmharness.errors import CaseValidationError, EngineFailureError, EngineTimeoutError
from qmharness.schemas import (
    FAMILIES_BY_MODE,
    BuildFingerprint,
    CaseResult,
    CaseSpec,
    RunMode,
    RunReport,
    runs_in,
)

_STATISTICS_KIND_HANDLERS = {
    "determinism": statistics.check_determinism,
    "ci_coverage": statistics.check_ci_coverage,
}


def _run_case(case: CaseSpec, client: QuantModelingClient, *, timeout_s: float) -> CaseResult:
    if case.family == "golden":
        return golden.check_golden(case, client, timeout_s=timeout_s)
    if case.family == "cross_engine":
        return cross_engine.check_cross_engine(case, client, timeout_s=timeout_s)
    if case.family == "invariants":
        return invariants.check_invariant(case, client, timeout_s=timeout_s)
    if case.family == "convergence":
        return convergence.check_mc_convergence(case, client, timeout_s=timeout_s)
    if case.family == "greeks":
        return greeks.check_greeks_cross_method(case, client, timeout_s=timeout_s)
    if case.family == "statistics":
        kind = case.family_params.get("kind", "determinism")
        handler = _STATISTICS_KIND_HANDLERS.get(kind)
        if handler is None:
            raise CaseValidationError(
                f"unknown statistics kind {kind!r}", details={"case_id": case.id}
            )
        return handler(case, client, timeout_s=timeout_s)
    raise CaseValidationError(f"unknown check family {case.family!r}", details={"case_id": case.id})


def _apply_known_issue(case: CaseSpec, result: CaseResult) -> CaseResult:
    if case.known_issue is None:
        return result
    if result.verdict == "fail":
        message = f"known issue {case.known_issue}: {result.message}"
    else:
        message = f"passes now: if {case.known_issue} is fixed, drop `known_issue` from the case"
    return result.model_copy(update={"verdict": "warn", "message": message})


def run(
    cases: list[CaseSpec],
    *,
    mode: RunMode,
    client: QuantModelingClient,
    fingerprint: BuildFingerprint,
    timeout_s: float = 60.0,
    scale_timeout: Callable[[float], float] = lambda seconds: seconds,
) -> RunReport:
    """Runs the cases `mode` selects. `timeout_s` bounds each call to the module; a case
    with a `timeout_s` of its own gets that one, put through `scale_timeout` (the machine's
    load, read when the case starts), if it is longer."""
    started_at = datetime.now(UTC)
    families = FAMILIES_BY_MODE[mode]
    results: list[CaseResult] = []
    for case in cases:
        if case.family not in families or not runs_in(case.mode, mode):
            continue
        budget_s = timeout_s
        if case.timeout_s is not None:
            budget_s = max(timeout_s, scale_timeout(case.timeout_s))
        t0 = perf_counter()
        try:
            result = _run_case(case, client, timeout_s=budget_s)
            if result.verdict == "fail":
                result.cause = "check"
        except EngineFailureError as exc:
            result = CaseResult(
                case_id=case.id,
                family=case.family,
                verdict="fail",
                message=exc.message,
                cause="timeout" if isinstance(exc, EngineTimeoutError) else "engine",
            )
        result.duration_ms = int((perf_counter() - t0) * 1000)
        results.append(_apply_known_issue(case, result))
    ended_at = datetime.now(UTC)
    summary = {
        "pass": sum(1 for r in results if r.verdict == "pass"),
        "fail": sum(1 for r in results if r.verdict == "fail"),
        "warn": sum(1 for r in results if r.verdict == "warn"),
        "timeout": sum(1 for r in results if r.verdict == "fail" and r.cause == "timeout"),
    }
    return RunReport(
        run_id=new_id(),
        mode=mode,
        started_at=started_at,
        ended_at=ended_at,
        fingerprint=fingerprint,
        results=results,
        summary=summary,
    )
