"""The quick run's per-call timeout grows with the machine's load (quant-modeling #630)."""

from __future__ import annotations

import pytest
from qmharness.config import ModesConfig, load_scaled_timeout, quick_timeout

MODES = ModesConfig(quick_max_seconds=60, standard_max_seconds=600, quick_loaded_max_seconds=150)


def test_idle_machine_keeps_the_configured_timeout() -> None:
    assert quick_timeout(MODES, load_average=2.0, cpu_count=56) == 60.0


def test_timeout_grows_with_load_per_quarter_of_the_threads() -> None:
    # 56 threads: a load of 28 is twice a quarter of them.
    assert quick_timeout(MODES, load_average=28.0, cpu_count=56) == 120.0


def test_timeout_is_capped_under_the_stop_hook_budget() -> None:
    # Load 45 (the parallel builds of 2026-12-14) would ask for ~193 s.
    assert quick_timeout(MODES, load_average=45.0, cpu_count=56) == 150.0


def test_timeout_is_monotone_in_load() -> None:
    values = [quick_timeout(MODES, load_average=x, cpu_count=56) for x in range(0, 80, 5)]
    assert values == sorted(values)
    assert min(values) == 60.0


def test_reads_the_real_load_when_not_given() -> None:
    assert 60.0 <= quick_timeout(MODES) <= 150.0


def test_the_full_runs_timeout_scales_the_same_way() -> None:
    # test_real_module's full run: 120 s idle; at load 33 on 56 threads, ~283 s.
    assert load_scaled_timeout(120, 600, load_average=2.0, cpu_count=56) == 120.0
    assert load_scaled_timeout(120, 600, load_average=33.0, cpu_count=56) == pytest.approx(
        120.0 * 33 / 14
    )
    assert load_scaled_timeout(120, 600, load_average=200.0, cpu_count=56) == 600.0
