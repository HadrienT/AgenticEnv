"""Typed view of `configs/qmharness.yaml` (blueprint/06-CONFIG.md, WP09 §8). Loaded only
at the CLI/MCP boundary; `qmharness.runner`/`qmharness.compare`/`qmharness.checks.*`
never read YAML themselves (same convention as WP03/WP05's core-library-stays-config-free
decision)."""

from __future__ import annotations

import os

from corelib.config import load_yaml_config
from pydantic import BaseModel, ConfigDict


class TolerancesConfig(BaseModel):
    golden_abs: float
    cross_engine_rel: float
    cross_engine_sigma_multiple: float
    greeks_rel: float
    zero_tolerance_abs: float


class ModesConfig(BaseModel):
    quick_max_seconds: int
    standard_max_seconds: int
    # Ceiling of the quick run's per-call timeout once it is scaled by the machine's load
    # (`quick_timeout`). Kept under the Stop hook's own 180 s budget.
    quick_loaded_max_seconds: int = 150


def load_scaled_timeout(
    base_s: float,
    max_s: float,
    *,
    load_average: float | None = None,
    cpu_count: int | None = None,
) -> float:
    """`base_s` on an idle machine, times the load average per quarter of the hardware
    threads under load, capped at `max_s` (never below `base_s`; quant-modeling #630)."""
    if load_average is None:
        try:
            load_average = os.getloadavg()[0]
        except OSError:
            load_average = 0.0
    cpus = cpu_count or os.cpu_count() or 1
    factor = max(1.0, load_average / max(1.0, cpus / 4))
    return min(float(base_s) * factor, max(float(base_s), float(max_s)))


def quick_timeout(
    modes: ModesConfig, *, load_average: float | None = None, cpu_count: int | None = None
) -> float:
    """The quick run's per-call timeout, scaled by the load (quant-modeling #630).

    On an idle machine it is `quick_max_seconds`. Parallel builds (load 30-45 on the 56
    threads of the server) slowed the 10-year Heston case from about 20 s to 72-95 s, and
    a fixed 60 s turned that into a false failure. The timeout grows with the load per
    quarter of the hardware threads, up to `quick_loaded_max_seconds`.
    """
    return load_scaled_timeout(
        modes.quick_max_seconds,
        modes.quick_loaded_max_seconds,
        load_average=load_average,
        cpu_count=cpu_count,
    )


class ApiEntry(BaseModel):
    """Which module function prices `(instrument, model, method)`, and its input class."""

    instrument: str
    model: str
    method: str
    function: str
    input_class: str


class QmharnessConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    golden_dir: str
    # Relative to the target repo: its literature corpus (quant-modeling WP 34), read
    # with the golden cases. Its cases the Python API cannot price run in its ctest only.
    literature_dir: str | None = None
    build_dir: str
    build_preset: str
    # Relative to the target repo: the interpreter the module is built for and loaded by.
    worker_python: str
    # Relative to the target repo: what the module is compiled from.
    source_dirs: list[str]
    # Relative to the target repo: edits there make the Stop hook check prices.
    trigger_dirs: list[str]
    # Shown when the module is older than its sources.
    rebuild_hint: str
    tolerances: TolerancesConfig
    modes: ModesConfig
    api: list[ApiEntry]


def load_qmharness_config() -> QmharnessConfig:
    return load_yaml_config("qmharness.yaml", QmharnessConfig)
