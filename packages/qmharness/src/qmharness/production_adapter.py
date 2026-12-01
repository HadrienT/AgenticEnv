"""Prices a library product the way the site does, on a market the case chooses.

Runs inside `qmharness.worker`, in the target repo's interpreter: standard library
only, and never imported by the harness itself. It is the one place that knows the
target's API internals.

What is production here: the request is the Price page's own body for that product
and model (`api/app/page_requests.json`), and it goes through
`pricing_service.price_scripted_product`, the function the `/api/price/scripted`
route calls: the template rendered from its terms and started today, the model's
steps a year, Heston's QE price run beside its Euler risks run, the device choice,
multilevel Monte Carlo under local vol, the market's forward curve. Only the market
is replaced, at the two functions that read the database: the stored snapshot
(`market_snapshot.local_vol_market`) and the stochastic-vol calibration
(`stochastic_vol.calibrate`). The case gives that market: a spot, a flat rate and
dividend yield (as a flat forward curve, the shape `QM_OPTION_DATA=chain_iv` hands
the models), a flat local vol, Heston parameters, and an SLV leverage of 1 (SLV is
then Heston).

Black-Scholes is priced on typed inputs (spot, vol, rate, dividend): with a ticker,
the site reads its vol off the stored SVI smile, which a flat market does not need.
"""

from __future__ import annotations

import json
import math
import re
import sys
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
    sys.path.insert(0, str(root / "api"))
    from app import chain_iv, market_snapshot, pricing_service, stochastic_vol  # type: ignore
    from app.schemas import ScriptedProductRequest  # type: ignore

    current: dict[str, Any] = {}

    def local_vol_market(ticker: str, rate: Any, valuation_date: date, horizon: Any) -> Any:
        m = current["market"]
        spot, r, q = float(m["spot"]), float(m["rate"]), float(m.get("dividend", 0.0))
        vol = float(m.get("local_vol", 0.2))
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
                horizon=float(horizon or 1.0),
                market_rate=r,
                carry=r - q,
                rate=r,
                dividend=q,
                typed=False,
            ),
            curve=chain_iv.MarketCurve(
                times=_CURVE_TIMES,
                forwards=tuple(spot * math.exp((r - q) * t) for t in _CURVE_TIMES),
                discounts=tuple(math.exp(-r * t) for t in _CURVE_TIMES),
            ),
        )

    def calibrate(market: Any) -> Any:
        heston = current["market"].get("heston")
        if not heston:
            raise stochastic_vol.CalibrationUnavailable("the case gives no Heston parameters")
        return stochastic_vol.StochasticVol(
            ticker=market.ticker,
            snapshot=market.valuation_date,
            heston={k: float(heston[k]) for k in stochastic_vol.HESTON_KEYS},
            iv_rmse=0.0,
            iv_worst=0.0,
            n_quotes=0,
            n_maturities=0,
            feller=2 * heston["kappa"] * heston["theta"] >= heston["xi"] ** 2,
            leverage_flat=(1.0,) * 4,
            leverage_T_grid=(1e-3, _CURVE_TIMES[-1]),
            leverage_min=1.0,
            leverage_max=1.0,
            leverage_clamped_share=0.0,
            leverage_clamped_mass=0.0,
            n_particles=0,
            seconds=0.0,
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
    if model == "black_scholes":
        del body["ticker"]
        body.update(
            spot=market["spot"],
            vol=market["local_vol"],
            rate=market["rate"],
            dividend=market.get("dividend", 0.0),
        )
    state["current"]["market"] = market
    response = state["service"].price_scripted_product(state["request_class"](**body))
    dates = _DATE.findall(response.script or "")
    maturity = (date.fromisoformat(dates[-1]) - date.fromisoformat(valuation_date)).days / 365.0
    return {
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
