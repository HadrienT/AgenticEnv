"""WP09 §3.1: a golden case is a frozen, externally-verified price. Any nonzero drift
beyond its tolerance is a regression, never absorbed silently.

`tolerance` keys:
- `abs`: the reference's own precision (its rounding, an approximation's error);
- `std_errors`: for a Monte-Carlo price, that many of the standard errors the engine
  reports, added to `abs` -- the run's noise, which a fixed number cannot follow.

Other keys of `expected` (production cases on an option chain: `heston.kappa`,
`heston.iv_rmse`...) are what the site calibrated, each checked against
`tolerance.<key>`, which is required for it: a parameter has no default precision.

`family_params.maturity_years` (production cases): the maturity the reference was
computed for. The template renders the contract's dates; if they move (a calendar,
a template change), the reference no longer prices the same contract and the case
says so instead of reporting a price move.
"""

from __future__ import annotations

from qmharness.driver import QuantModelingClient
from qmharness.errors import CaseValidationError
from qmharness.schemas import CaseResult, CaseSpec

_MATURITY_SLACK = 1.0e-9


def _other_keys(case: CaseSpec, extra: dict[str, float]) -> list[str]:
    assert case.expected is not None
    off = []
    for key, want in case.expected.items():
        if key == "price":
            continue
        if key not in case.tolerance:
            raise CaseValidationError(
                f"case {case.id!r} expects {key!r} without a tolerance for it",
                details={"case_id": case.id},
            )
        got = extra.get(key)
        if got is None:
            off.append(f"{key} not returned")
        elif abs(got - want) > case.tolerance[key]:
            off.append(f"{key} {got:.6g}, expected {want:.6g} +- {case.tolerance[key]:.3g}")
    return off


def check_golden(case: CaseSpec, client: QuantModelingClient, *, timeout_s: float) -> CaseResult:
    if case.expected is None or "price" not in case.expected:
        raise CaseValidationError(
            f"golden case {case.id!r} has no expected.price", details={"case_id": case.id}
        )
    outcome = client.price(case, timeout_s=timeout_s)
    expected_price = case.expected["price"]
    observed = {"price": outcome.price, **outcome.extra}
    if outcome.std_error is not None:
        observed["std_error"] = outcome.std_error

    maturity = case.family_params.get("maturity_years")
    rendered = outcome.extra.get("maturity_years")
    if maturity is not None and (
        rendered is None or abs(rendered - float(maturity)) > _MATURITY_SLACK
    ):
        return CaseResult(
            case_id=case.id,
            family="golden",
            verdict="fail",
            message=(
                f"the contract changed: maturity {rendered} years, the reference is for "
                f"{maturity}; recompute the reference for the new dates"
            ),
            observed=observed,
            expected=case.expected,
        )

    # No standard error: the engine priced it exactly (a closed form the site takes
    # for that product and model), and only `abs` applies.
    k = case.tolerance.get("std_errors", 0.0)
    tol = case.tolerance.get("abs", 1.0e-8) + k * (outcome.std_error or 0.0)
    diff_abs = abs(outcome.price - expected_price)
    diff_rel = diff_abs / abs(expected_price) if expected_price != 0 else diff_abs
    passed = diff_abs <= tol
    off = _other_keys(case, outcome.extra)
    if passed and off:
        return CaseResult(
            case_id=case.id,
            family="golden",
            verdict="fail",
            message="price within tolerance, but " + "; ".join(off),
            observed=observed,
            expected=case.expected,
            diff_abs=diff_abs,
            diff_rel=diff_rel,
        )
    noise = (
        f" = {diff_abs / outcome.std_error:.1f} standard errors"
        if outcome.std_error is not None
        else ""
    )
    return CaseResult(
        case_id=case.id,
        family="golden",
        verdict="pass" if passed else "fail",
        message=(
            f"within tolerance (off by {diff_abs:.2e}{noise})"
            if passed
            else (
                f"price {outcome.price:.6g}, reference {expected_price:.6g}: off by "
                f"{diff_abs:.3e}{noise} (tolerance {tol:.3e})"
            )
        ),
        observed=observed,
        expected=case.expected,
        diff_abs=diff_abs,
        diff_rel=diff_rel,
    )
