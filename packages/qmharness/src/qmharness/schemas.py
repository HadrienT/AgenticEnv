"""Domain schemas for qmharness (blueprint/wp/WP09-numerical-harness.md §3, §6).

`CaseSpec.family_params` is a deliberately flexible bag: each check family (golden,
cross_engine, invariants, convergence, statistics, greeks) needs different auxiliary
parameters (which invariant, which methods to cross-check, which N values to sweep...),
and exploding `CaseSpec` with one optional field per family would make it unreadable.
Each `qmharness.checks.<family>` module documents the keys it reads from this dict.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

CheckFamily = Literal["golden", "cross_engine", "invariants", "convergence", "statistics", "greeks"]
RunMode = Literal["quick", "standard", "full"]
Verdict = Literal["pass", "fail", "warn"]
# Why a case did not pass: the check itself (a wrong price, a broken invariant), no price
# within the time budget, or a module that crashed or refused the call.
FailureCause = Literal["check", "timeout", "engine"]

# WP09 §4: quick must stay cheap enough that an agent runs it without hesitating.
FAMILIES_BY_MODE: dict[RunMode, tuple[CheckFamily, ...]] = {
    "quick": ("golden", "invariants"),
    "standard": ("golden", "invariants", "cross_engine", "greeks"),
    "full": ("golden", "invariants", "cross_engine", "greeks", "convergence", "statistics"),
}


_MODE_RANK: dict[RunMode, int] = {"quick": 0, "standard": 1, "full": 2}


def runs_in(case_mode: RunMode, run_mode: RunMode) -> bool:
    return _MODE_RANK[case_mode] <= _MODE_RANK[run_mode]


class CaseSpec(BaseModel):
    """One versioned test case, loaded from `benchmarks/golden/*.yaml` (WP09 §3, §6)."""

    id: str
    family: CheckFamily
    instrument: str
    model: str
    method: str
    engine: str
    inputs: dict[str, Any] = Field(default_factory=dict)
    expected: dict[str, float] | None = None
    tolerance: dict[str, float] = Field(default_factory=dict)
    source: str | None = None
    # A bug already reported (an issue URL): the case still runs, but a failure is a
    # `warn` that points at the issue instead of a red that hides new regressions.
    known_issue: str | None = None
    # The cheapest mode that runs it: a slow case (a production price under every
    # model) is in `standard`, so that `quick` stays fast enough for every turn.
    mode: RunMode = "quick"
    # Seconds one call of this case may take on an idle machine, when that is more than the
    # run's own per-call timeout; the run scales it with the load. It only ever raises the
    # run's timeout. Say next to it what was measured (issue #114).
    timeout_s: float | None = Field(default=None, gt=0)
    tags: list[str] = Field(default_factory=list)
    family_params: dict[str, Any] = Field(default_factory=dict)


class EngineOutcome(BaseModel):
    """One `price()` call's result. `extra` carries engine-specific numeric diagnostics
    (e.g. `n_paths`, `ci_half_width`) without hardcoding every possible field."""

    price: float
    std_error: float | None = None
    extra: dict[str, float] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)


class GreeksOutcome(BaseModel):
    values: dict[str, float]
    std_errors: dict[str, float] = Field(default_factory=dict)


class BuildFingerprint(BaseModel):
    """WP09 §8: two runs are only comparable if these fields agree exactly."""

    commit: str
    build_preset: str
    compiler: str
    compiler_version: str
    optimization: str
    module_path: str
    module_sha256: str


class CaseResult(BaseModel):
    case_id: str
    family: CheckFamily
    verdict: Verdict
    message: str
    # Set when the case failed, or would have without its `known_issue`. Not stored in
    # `eval.*`: None on a run read back from there, whose message still says it.
    cause: FailureCause | None = None
    observed: dict[str, float] = Field(default_factory=dict)
    expected: dict[str, float] | None = None
    diff_abs: float | None = None
    diff_rel: float | None = None
    duration_ms: int = 0


class RunReport(BaseModel):
    run_id: str
    mode: RunMode
    started_at: datetime
    ended_at: datetime
    fingerprint: BuildFingerprint
    results: list[CaseResult] = Field(default_factory=list)
    # Counts by verdict, plus `timeout`: how many of the `fail` are timeouts, not prices.
    summary: dict[str, int] = Field(default_factory=dict)
    # What makes the run less meaningful than it looks, e.g. a module older than the
    # sources it was built from.
    warnings: list[str] = Field(default_factory=list)


class ComparisonCaseDiff(BaseModel):
    case_id: str
    baseline_price: float
    candidate_price: float
    diff_abs: float
    diff_rel: float
    verdict: Verdict
    note: str = ""


class ComparisonReport(BaseModel):
    comparable: bool
    refusal_reason: str | None = None
    baseline_fingerprint: BuildFingerprint | None = None
    candidate_fingerprint: BuildFingerprint | None = None
    diffs: list[ComparisonCaseDiff] = Field(default_factory=list)
    regressions: list[str] = Field(default_factory=list)
