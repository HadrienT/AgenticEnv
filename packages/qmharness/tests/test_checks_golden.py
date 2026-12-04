from __future__ import annotations

import pytest
from qmharness.checks.golden import check_golden
from qmharness.errors import CaseValidationError
from qmharness.schemas import CaseSpec, EngineOutcome


def test_check_golden_passes_within_tolerance(base_case: CaseSpec, fake_client) -> None:
    case = base_case.model_copy(update={"expected": {"price": 9.4134}, "tolerance": {"abs": 1e-3}})
    fake_client.price_fn = lambda c: EngineOutcome(price=9.4135)
    result = check_golden(case, fake_client, timeout_s=5.0)
    assert result.verdict == "pass"
    assert result.diff_abs is not None and result.diff_abs < 1e-3


def test_check_golden_fails_beyond_tolerance(base_case: CaseSpec, fake_client) -> None:
    case = base_case.model_copy(update={"expected": {"price": 9.4134}, "tolerance": {"abs": 1e-6}})
    fake_client.price_fn = lambda c: EngineOutcome(price=9.50)
    result = check_golden(case, fake_client, timeout_s=5.0)
    assert result.verdict == "fail"


def test_check_golden_requires_expected_price(base_case: CaseSpec, fake_client) -> None:
    case = base_case.model_copy(update={"expected": None})
    with pytest.raises(CaseValidationError):
        check_golden(case, fake_client, timeout_s=5.0)


def _mc_case(base_case: CaseSpec, **family_params: float) -> CaseSpec:
    return base_case.model_copy(
        update={
            "expected": {"price": 10.0},
            "tolerance": {"abs": 1e-3, "std_errors": 4.0},
            "family_params": family_params,
        }
    )


def test_a_monte_carlo_price_gets_its_standard_errors_on_top(
    base_case: CaseSpec, fake_client
) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=10.039, std_error=0.01)

    result = check_golden(_mc_case(base_case), fake_client, timeout_s=5.0)

    assert result.verdict == "pass"
    assert "3.9 standard errors" in result.message


def test_beyond_its_standard_errors_a_monte_carlo_price_fails(
    base_case: CaseSpec, fake_client
) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=10.05, std_error=0.01)

    result = check_golden(_mc_case(base_case), fake_client, timeout_s=5.0)

    assert result.verdict == "fail"
    assert "5.0 standard errors" in result.message


def test_an_exact_price_has_only_the_absolute_tolerance(base_case: CaseSpec, fake_client) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=10.002)

    assert check_golden(_mc_case(base_case), fake_client, timeout_s=5.0).verdict == "fail"


def test_a_moved_contract_is_reported_as_such_not_as_a_price_move(
    base_case: CaseSpec, fake_client
) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(
        price=10.0, std_error=0.01, extra={"maturity_years": 1.0027}
    )

    result = check_golden(_mc_case(base_case, maturity_years=1.0), fake_client, timeout_s=5.0)

    assert result.verdict == "fail"
    assert result.message.startswith("the contract changed: maturity 1.0027")


def _calibrated_case(base_case: CaseSpec) -> CaseSpec:
    return base_case.model_copy(
        update={
            "expected": {"price": 10.0, "heston.kappa": 3.0},
            "tolerance": {"abs": 1e-2, "heston.kappa": 0.15},
        }
    )


def test_a_calibrated_parameter_is_checked_beside_the_price(
    base_case: CaseSpec, fake_client
) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=10.0, extra={"heston.kappa": 3.4})

    result = check_golden(_calibrated_case(base_case), fake_client, timeout_s=5.0)

    assert result.verdict == "fail"
    assert result.message == "price within tolerance, but heston.kappa 3.4, expected 3 +- 0.15"


def test_a_calibrated_parameter_within_its_tolerance_passes(
    base_case: CaseSpec, fake_client
) -> None:
    fake_client.price_fn = lambda c: EngineOutcome(price=10.0, extra={"heston.kappa": 2.9})

    assert check_golden(_calibrated_case(base_case), fake_client, timeout_s=5.0).verdict == "pass"


def test_an_expected_parameter_needs_its_own_tolerance(base_case: CaseSpec, fake_client) -> None:
    case = base_case.model_copy(
        update={"expected": {"price": 10.0, "heston.rho": -0.8}, "tolerance": {"abs": 1e-2}}
    )
    fake_client.price_fn = lambda c: EngineOutcome(price=10.0, extra={"heston.rho": -0.8})

    with pytest.raises(CaseValidationError, match="without a tolerance"):
        check_golden(case, fake_client, timeout_s=5.0)
