"""The production adapter stands in for every database read the site makes: a stand-in
`app` package plays the target's API, with no Postgres and no `PGHOST`."""

from __future__ import annotations

import ast
import dataclasses
import importlib.util
import json
import os
import sys
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

_DB = """
from contextlib import contextmanager
from typing import NamedTuple

class ChainIvRow(NamedTuple):
    expiry: object
    iv: float

@contextmanager
def _cursor():
    raise RuntimeError("PGHOST is not set")
    yield

def options_chain_iv_dividends(ticker, as_of):
    with _cursor():
        return []

def rates_latest(table, series_ids):
    with _cursor():
        return {}
"""

_MODULES = {
    "__init__.py": "",
    "db.py": _DB,
    "chain_iv.py": "",
    "market_snapshot.py": "def local_vol_market(*args):\n    raise AssertionError\n",
    "stochastic_vol.py": "def calibrate(market):\n    raise AssertionError\n",
    "pricing_service.py": "",
    "schemas.py": "class ScriptedProductRequest:\n    pass\n",
}


@pytest.fixture
def adapter(tmp_path: Path) -> Iterator[tuple[ModuleType, ModuleType]]:
    app = tmp_path / "api" / "app"
    app.mkdir(parents=True)
    for name, text in _MODULES.items():
        (app / name).write_text(text)
    (app / "page_requests.json").write_text(json.dumps({"requests": []}))
    path = Path(__file__).parents[1] / "src" / "qmharness" / "production_adapter.py"
    spec = importlib.util.spec_from_file_location("qmharness_production_adapter_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    saved = dict(sys.modules)
    try:
        state = module._setup(tmp_path)
        yield state, sys.modules["app.db"]
    finally:
        sys.path.remove(str(tmp_path / "api"))
        for name in set(sys.modules) - set(saved):
            del sys.modules[name]


def test_the_chain_s_dividends_come_from_the_case(adapter: tuple[dict, ModuleType]) -> None:
    state, db = adapter
    state["current"]["market"] = {"chain": {"dividends": [[0.5, 1.25]]}}
    assert db.options_chain_iv_dividends("SYNTH", None) == [(0.5, 1.25)]

    state["current"]["market"] = {"chain": {}}
    assert db.options_chain_iv_dividends("SYNTH", None) == []

    state["current"]["market"] = {"spot": 100.0}
    assert db.options_chain_iv_dividends("SYNTH", None) == []


def test_a_read_the_adapter_misses_is_named(adapter: tuple[dict, ModuleType]) -> None:
    _, db = adapter
    with pytest.raises(RuntimeError, match=r"db\.rates_latest reads the market database"):
        db.rates_latest("t", [])


_TARGET = Path(os.environ.get("QM_REPO", str(Path.home() / "quant-modeling")))
_STOCHASTIC_VOL = _TARGET / "api" / "app" / "stochastic_vol.py"


def _load_adapter() -> ModuleType:
    path = Path(__file__).parents[1] / "src" / "qmharness" / "production_adapter.py"
    spec = importlib.util.spec_from_file_location("qmharness_production_adapter_fields", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _target_stochastic_vol() -> SimpleNamespace:
    """The target's `StochasticVol` fields and the two constants the adapter reads,
    from its source: importing it would need the `quantmodeling` build."""
    tree = ast.parse(_STOCHASTIC_VOL.read_text())
    constants: dict[str, object] = {}
    fields: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in (
                "HESTON_KEYS",
                "SLV_PDE_STEPS_PER_YEAR",
            ):
                constants[target.id] = ast.literal_eval(node.value)
        if isinstance(node, ast.ClassDef) and node.name == "StochasticVol":
            fields = [
                s.target.id
                for s in node.body
                if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
            ]
    assert fields, f"no StochasticVol dataclass in {_STOCHASTIC_VOL}"
    cls = dataclasses.make_dataclass("StochasticVol", fields, frozen=True)
    return SimpleNamespace(StochasticVol=cls, **constants)


@pytest.mark.skipif(not _STOCHASTIC_VOL.is_file(), reason="no quant-modeling checkout")
def test_the_flat_calibration_builds_the_target_s_stochastic_vol() -> None:
    # #134: the target's StochasticVol changed and every flat Heston / SLV case broke,
    # seen only by the real-module run. This fails as soon as the dataclass moves.
    adapter = _load_adapter()
    stochastic_vol = _target_stochastic_vol()
    market = SimpleNamespace(
        ticker="SYNTH",
        valuation_date=date(2026, 1, 2),
        K_grid=[2.0, 5000.0],
        T_grid=[1e-3, 40.0],
    )
    heston = {"v0": 0.04, "kappa": 1.5, "theta": 0.04, "xi": 0.3, "rho": -0.7}

    fields = adapter._checked(
        stochastic_vol, adapter.flat_calibration(market, heston, stochastic_vol)
    )
    built = stochastic_vol.StochasticVol(**fields)

    # Leverage 1 everywhere, K-major on the flat market's own two-node grids.
    assert len(built.leverage_flat) == len(built.leverage_K_grid) * len(built.leverage_T_grid)
    assert set(built.leverage_flat) == {1.0}
    assert built.leverage_K_grid == (2.0, 5000.0)


def test_a_changed_stochastic_vol_is_named() -> None:
    adapter = _load_adapter()
    stochastic_vol = SimpleNamespace(
        StochasticVol=dataclasses.make_dataclass("StochasticVol", ["ticker", "n_particles"]),
    )
    with pytest.raises(RuntimeError, match=r"lacks \['n_particles'\] and passes \['seconds'\]"):
        adapter._checked(stochastic_vol, {"ticker": "SYNTH", "seconds": 0.0})
