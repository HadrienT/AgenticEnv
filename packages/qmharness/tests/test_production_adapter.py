"""The production adapter stands in for every database read the site makes: a stand-in
`app` package plays the target's API, with no Postgres and no `PGHOST`."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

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
