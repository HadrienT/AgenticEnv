"""Prices a library product the way the site does, on a market the case chooses.

Runs inside `qmharness.worker`, in the target repo's interpreter: standard library
only, and never imported by the harness itself. It is the one place that knows the
target's API internals.

What is production here: the request is the Price page's own body for that product
and model (`api/app/page_requests.json`), and it goes through
`pricing_service.price_scripted_product`, the function the `/api/price/scripted`
route calls: the template rendered from its terms and started today, the model's
steps a year, Heston's QE price run beside its Euler risks run, the device choice,
multilevel Monte Carlo under local vol, the market's forward curve. The process runs
with production's market settings (`QM_OPTION_DATA=chain_iv`, `QM_VOL_SURFACE=essvi`)
and a throw-away calibration store (`QM_DATA_DIR`), so that nothing it calibrates
lands in the target's store.

A case's market is one of two kinds:

- a flat market (`spot`, `rate`, `dividend`, `local_vol`, `heston`): the database
  reads are replaced all the same (none reaches the target's database; the
  snapshot is dated on the valuation date), and the two functions that build a
  market from them are replaced, the stored snapshot
  (`market_snapshot.local_vol_market`: a flat forward curve, a flat local vol) and
  the stochastic-vol calibration (`stochastic_vol.calibrate`: those Heston
  parameters, SLV leverage 1). Black-Scholes is then priced on typed inputs.
- an option chain (`chain`: rows of `options.chain_iv`, its accepted expiries, the
  spot, optionally its `dividends`): only the database reads are replaced
  (`db.options_chain_iv*`, `db.price_on_or_before`), and the site calibrates as it
  does on SPY -- cleaning, eSSVI surface, Dupire grid, the Heston fit to that
  surface, SLV's leverage by the forward Fokker-Planck PDE; Black-Scholes reads its
  vol off the smile, as the page's request does with a ticker.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

_CURVE_TIMES = (0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 7.0, 10.0, 15.0, 20.0, 30.0, 40.0)
_DATE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})\b", re.M)
_TICKER = "SYNTH"
_state: dict[str, Any] = {}


def _setup(root: Path) -> dict[str, Any]:
    if _state:
        return _state
    os.environ.update(
        QM_OPTION_DATA="chain_iv",
        QM_VOL_SURFACE="essvi",
        QM_STORAGE="local",
        QM_DATA_DIR=tempfile.mkdtemp(prefix="qmharness-store-"),
    )
    sys.path.insert(0, str(root / "api"))
    from app import chain_iv, db, market_snapshot, pricing_service, stochastic_vol  # type: ignore
    from app.schemas import ScriptedProductRequest  # type: ignore

    current: dict[str, Any] = {}
    stored_market = market_snapshot.local_vol_market
    stored_calibration = stochastic_vol.calibrate

    def chain() -> dict[str, Any]:
        found = current["market"].get("chain")
        if found is None:
            raise RuntimeError("a flat market reads no database")
        return found  # type: ignore[no-any-return]

    def rows() -> list[Any]:
        if "rows" not in current:
            current["rows"] = [
                db.ChainIvRow(**{**r, "expiry": date.fromisoformat(r["expiry"])})
                for r in chain()["rows"]
            ]
        return current["rows"]  # type: ignore[no-any-return]

    def load(ticker: str, as_of: date) -> Any:
        # A flat market is "stored" on the valuation date: the site asks for the
        # snapshot's date (the product's horizon) before it builds the market.
        flat = "chain" not in current["market"]
        snapshot = date.fromisoformat(
            current["valuation_date"] if flat else chain()["valuation_date"]
        )
        return db.ChainIvLoad(
            snapshot_date=snapshot,
            row_count=0 if flat else len(rows()),
            checksum=None,
            method_version=1,
            curve_source="parity",
        )

    db.options_chain_iv_load_on_or_before = load
    db.price_on_or_before = lambda ticker, as_of: (
        date.fromisoformat(chain()["valuation_date"]),
        float(chain()["spot"]),
    )
    db.options_chain_iv_expiries = lambda ticker, as_of: [
        db.ChainIvExpiry(**{**e, "expiry": date.fromisoformat(e["expiry"])})
        for e in chain()["expiries"]
    ]
    db.options_chain_iv = lambda ticker, as_of: rows()
    # The chain's discrete cash dividends, `[ttm, amount]` pairs; none by default,
    # as for an index priced by parity.
    db.options_chain_iv_dividends = lambda ticker, as_of: (
        [(float(t), float(a)) for t, a in chain().get("dividends", [])]
        if "chain" in current["market"]
        else []
    )

    def unreplaced(*args: Any, **kwargs: Any) -> Any:
        # A read added to the site after this adapter: name it, rather than let it
        # surface as "PGHOST is not set", which reads like a missing environment.
        caller = sys._getframe(1).f_code.co_name
        raise RuntimeError(
            f"db.{caller} reads the market database, and the harness does not "
            "replace it: production_adapter.py must stand in for it"
        )

    db._cursor = unreplaced

    def local_vol_market(ticker: str, rate: Any, valuation_date: date, horizon: Any) -> Any:
        if "chain" in current["market"]:
            return stored_market(ticker, rate, valuation_date, horizon)
        m = current["market"]
        spot, r, q = float(m["spot"]), float(m["rate"]), float(m.get("dividend", 0.0))
        vol = float(m.get("local_vol", 0.2))
        horizon = float(horizon or 1.0)
        return market_snapshot.LocalVolMarket(
            ticker=ticker,
            valuation_date=valuation_date,
            spot=spot,
            dividend=q,
            K_grid=[spot * 0.02, spot * 50.0],
            T_grid=[1e-3, _CURVE_TIMES[-1]],
            sigma_loc_flat=[vol] * 4,
            rate=r,
            carry=chain_iv.MarketCarry(
                horizon=horizon,
                market_rate=r,
                carry=r - q,
                rate=r,
                dividend=q,
                typed=False,
                # exp(-r t) counts calendar time: the years of interest are t itself.
                interest=horizon,
            ),
            curve=chain_iv.MarketCurve(
                times=_CURVE_TIMES,
                forwards=tuple(spot * math.exp((r - q) * t) for t in _CURVE_TIMES),
                discounts=tuple(math.exp(-r * t) for t in _CURVE_TIMES),
            ),
        )

    def calibrate(market: Any) -> Any:
        if "chain" in current["market"]:
            return stored_calibration(market)
        heston = current["market"].get("heston")
        if not heston:
            raise stochastic_vol.CalibrationUnavailable("the case gives no Heston parameters")
        return stochastic_vol.StochasticVol(
            **_checked(stochastic_vol, flat_calibration(market, heston, stochastic_vol))
        )

    market_snapshot.local_vol_market = local_vol_market
    stochastic_vol.calibrate = calibrate
    pages = json.loads((root / "api" / "app" / "page_requests.json").read_text())["requests"]
    _state.update(
        current=current,
        service=pricing_service,
        request_class=ScriptedProductRequest,
        pages={(p["product"], p["model"]): p["body"] for p in pages},
    )
    return _state


def flat_calibration(market: Any, heston: dict[str, Any], stochastic_vol: Any) -> dict[str, Any]:
    """The fields of the target's `stochastic_vol.StochasticVol` for a flat market:
    the case's Heston parameters, SLV leverage 1 on the flat local-vol market's own
    two-node grids (`local_vol_market` above), so that SLV prices as Heston.

    The leverage is not calibrated: `leverage_method` and `leverage_steps_per_year`
    say what the site's calibration would have used, and only label the response."""
    return {
        "ticker": market.ticker,
        "snapshot": market.valuation_date,
        "heston": {k: float(heston[k]) for k in stochastic_vol.HESTON_KEYS},
        "iv_rmse": 0.0,
        "iv_worst": 0.0,
        "n_quotes": 0,
        "n_maturities": 0,
        "feller": 2 * heston["kappa"] * heston["theta"] >= heston["xi"] ** 2,
        "leverage_flat": (1.0,) * 4,
        "leverage_K_grid": tuple(float(k) for k in market.K_grid),
        "leverage_T_grid": tuple(float(t) for t in market.T_grid),
        "leverage_min": 1.0,
        "leverage_max": 1.0,
        "leverage_clamped_share": 0.0,
        "leverage_clamped_mass": 0.0,
        "leverage_method": "fokker_planck_pde",
        "leverage_steps_per_year": int(stochastic_vol.SLV_PDE_STEPS_PER_YEAR),
        "seconds": 0.0,
    }


def _checked(stochastic_vol: Any, fields: dict[str, Any]) -> dict[str, Any]:
    """`fields`, or an error naming every field the target's `StochasticVol` gained or
    lost since `flat_calibration` was written: a change of that dataclass must stop
    the flat Heston and SLV cases loudly, not as a bare TypeError (#134)."""
    import dataclasses

    expected = {f.name for f in dataclasses.fields(stochastic_vol.StochasticVol)}
    missing, unknown = sorted(expected - set(fields)), sorted(set(fields) - expected)
    if missing or unknown:
        raise RuntimeError(
            "stochastic_vol.StochasticVol changed: production_adapter.flat_calibration "
            f"lacks {missing} and passes {unknown} it no longer has"
        )
    return fields


def price(root: Path, product: str, model: str, inputs: dict[str, Any]) -> dict[str, Any]:
    state = _setup(root)
    body = state["pages"].get((product, model))
    if body is None:
        raise ValueError(f"the Price page sends no request for {product} under {model}")
    market = inputs["market"]
    valuation_date = inputs["valuation_date"]
    body = {
        **body,
        **inputs.get("overrides", {}),
        "ticker": _TICKER,
        "valuation_date": valuation_date,
    }
    for field in ("terms", "maturity"):
        if field in inputs:
            body[field] = inputs[field]
    if model == "black_scholes" and "chain" not in market:
        del body["ticker"]
        body.update(
            spot=market["spot"],
            vol=market["local_vol"],
            rate=market["rate"],
            dividend=market.get("dividend", 0.0),
        )
    if state["current"].get("market") is not market:
        state["current"].pop("rows", None)
    state["current"]["market"] = market
    state["current"]["valuation_date"] = valuation_date
    response = state["service"].price_scripted_product(state["request_class"](**body))
    dates = _DATE.findall(response.script or "")
    maturity = (date.fromisoformat(dates[-1]) - date.fromisoformat(valuation_date)).days / 365.0
    calibrated: dict[str, float] = {}
    calibration = response.model_choice.calibration if response.model_choice else None
    if calibration is not None:
        raw = calibration if isinstance(calibration, dict) else calibration.model_dump()
        for key in ("v0", "kappa", "theta", "xi", "rho", "iv_rmse", "iv_worst"):
            value = (raw.get("heston") or {}).get(key)
            if isinstance(value, (int, float)):
                calibrated[f"heston.{key}"] = float(value)
        if isinstance(raw.get("flat_vol"), (int, float)):
            calibrated["flat_vol"] = float(raw["flat_vol"])
    return {
        "calibration": calibrated,
        "npv": response.npv,
        "mc_std_error": response.mc_std_error,
        "diagnostics": response.diagnostics or "",
        "model": response.model_choice.model if response.model_choice else model,
        "maturity_years": maturity,
        "warnings": [
            w.get("code") if isinstance(w, dict) else getattr(w, "code", str(w))
            for w in (response.warnings or [])
        ],
    }
