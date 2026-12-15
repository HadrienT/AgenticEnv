"""The harness against the real `quantmodeling` build, when this machine has one."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from qmharness.config import load_qmharness_config, load_scaled_timeout, quick_timeout
from qmharness.errors import ModuleFingerprintError
from qmharness.session import locate_build, run_build

_ROOT = Path(os.environ.get("QM_REPO", str(Path.home() / "quant-modeling")))


def _has_build() -> bool:
    try:
        locate_build(_ROOT, load_qmharness_config())
    except ModuleFingerprintError:
        return False
    return True


pytestmark = pytest.mark.skipif(not _has_build(), reason="no quantmodeling build on this machine")

# The full run's per-call timeout on an idle machine: above the slowest case run alone
# (prod_european-call_slv_andersen_case_ii, 137 s; AgenticEnv#114). Under parallel builds
# the slow cases need more (case_i timed out at 120 s at load ~33): it scales with the load
# like the quick run's (quant-modeling #630), up to the standard mode's ceiling.
_FULL_TIMEOUT_S = 180


def test_full_run_passes_on_the_real_module() -> None:
    config = load_qmharness_config()
    timeout_s = load_scaled_timeout(_FULL_TIMEOUT_S, config.modes.standard_max_seconds)
    report = run_build(_ROOT, config=config, mode="full", timeout_s=timeout_s)

    failures = [f"{r.case_id}: {r.message}" for r in report.results if r.verdict == "fail"]
    assert failures == []
    # Only a case marked `known_issue` can warn, and none is marked today: a warning
    # means a flag went stale or a new one was added without updating this test.
    warned = [f"{r.case_id}: {r.message}" for r in report.results if r.verdict == "warn"]
    assert warned == []


def test_a_wrong_reference_value_is_detected(tmp_path: Path) -> None:
    (tmp_path / "wrong.yaml").write_text(
        """
- id: wrong_price
  family: golden
  instrument: EquityEuropeanOption
  model: black_scholes
  method: analytic
  engine: analytic
  inputs:
    {option_type: call, spot: 100.0, strike: 100.0, rate: 0.03, vol: 0.2, maturity_years: 1.0}
  expected: {price: 9.5}
  tolerance: {abs: 1.0e-4}
"""
    )

    # Only the wrong case: without the target repo's literature corpus.
    config = load_qmharness_config().model_copy(update={"literature_dir": None})
    report = run_build(
        _ROOT,
        config=config,
        mode="quick",
        timeout_s=quick_timeout(config.modes),
        golden_dir=str(tmp_path),
    )

    assert report.summary == {"pass": 0, "fail": 1, "warn": 0}
