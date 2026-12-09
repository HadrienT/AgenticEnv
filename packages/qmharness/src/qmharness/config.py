"""Typed view of `configs/qmharness.yaml` (blueprint/06-CONFIG.md, WP09 §8). Loaded only
at the CLI/MCP boundary; `qmharness.runner`/`qmharness.compare`/`qmharness.checks.*`
never read YAML themselves (same convention as WP03/WP05's core-library-stays-config-free
decision)."""

from __future__ import annotations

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
