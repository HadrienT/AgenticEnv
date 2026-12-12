from __future__ import annotations

from qmharness.config import load_qmharness_config
from qmharness.schemas import CaseSpec
from qmharness.session import runnable_from_python


def _case(instrument: str, model: str, method: str) -> CaseSpec:
    return CaseSpec(
        id="c", family="golden", instrument=instrument, model=model, method=method, engine=method
    )


def test_a_case_of_the_api_table_runs_from_python() -> None:
    config = load_qmharness_config()
    assert runnable_from_python(_case("EquityEuropeanOption", "black_scholes", "analytic"), config)


def test_a_production_case_runs_from_python() -> None:
    config = load_qmharness_config()
    assert runnable_from_python(_case("Autocall", "heston", "production"), config)


def test_a_case_only_the_cpp_runner_reaches_is_left_to_ctest() -> None:
    config = load_qmharness_config()
    assert not runnable_from_python(_case("EquityVanillaOption", "heston", "cos"), config)
