"""Writes `benchmarks/golden/production_*.yaml`: the site's own products, priced the
way the Price page asks for them, against references from the literature.

Run with the target repo's interpreter (it has numpy and scipy, and the contract's
dates come from the target's own templates):

    ~/quant-modeling/.venv/bin/python -I benchmarks/golden/tools/production_references.py \
        ~/quant-modeling

What comes from quant-modeling: only the contract -- the dates the template renders
for a product started today (`product_templates`, `validate_script`). Every price
comes from an independent source:

- closed forms from the literature, in `qmharness.oracles.analytic` (Black-Scholes,
  Hull §26.9-26.11, Heston after Andersen 2008), each tested against published
  numbers;
- for what is monitored or exercised at the contract's dates (barriers, lookback,
  Bermudan put), a backward quadrature of the exact Black-Scholes transition density
  between those dates (`_backward`): deterministic, second order in the grid step,
  checked here against Black-Scholes, against the continuous formulas as the dates
  get dense, and against the Broadie-Glasserman-Kou correction.
"""

from __future__ import annotations

import importlib.util
import math
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path

import numpy as np
from scipy.signal import fftconvolve

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "packages" / "qmharness" / "src"))
from qmharness.oracles.analytic import (  # noqa: E402
    barrier_price,
    black_scholes_price,
    cash_or_nothing_price,
    floating_lookback_call_price,
    heston_call_price,
    heston_cash_or_nothing_call_price,
)

VALUATION = date(2027, 1, 4)  # a Monday: one year later is 365 days, T = 1 exactly
STD_ERRORS = 4.0
GRID = 16001
BGK_BETA = 0.5826

# ------------------------------------------------------------------ the contract


_TARGET: dict[str, tuple[object, object]] = {}


def _target(root: Path) -> tuple[object, object]:
    if "loaded" in _TARGET:
        return _TARGET["loaded"]
    so = sorted((root / "build" / "pypkg").rglob("quantmodeling.cpython-*.so"))[0]
    spec = importlib.util.spec_from_file_location("quantmodeling", so)
    assert spec is not None and spec.loader is not None
    qm = importlib.util.module_from_spec(spec)
    sys.modules["quantmodeling"] = qm
    spec.loader.exec_module(qm)
    sys.path.insert(0, str(root / "api"))
    from app import product_templates  # type: ignore

    _TARGET["loaded"] = (qm, product_templates)
    return qm, product_templates


def contract_times(root: Path, product: str, terms: dict, maturity: float) -> list[float]:
    """The times (ACT/365F) of every date the product observes after today."""
    qm, templates = _target(root)
    script = templates.start_on(  # type: ignore[attr-defined]
        templates.render(product, terms, VALUATION, maturity=maturity),  # type: ignore[attr-defined]
        VALUATION,
    )
    parsed = qm.validate_script(  # type: ignore[attr-defined]
        script, VALUATION.isoformat(), "ACT/365F", {VALUATION.isoformat(): [100.0]}
    )
    return [float(e["t"]) for e in parsed["events"]]


# --------------------------------------------------- backward quadrature (Black-Scholes)


def _backward(
    s0: float,
    r: float,
    q: float,
    vol: float,
    times: list[float],
    payoff: Callable[[np.ndarray], np.ndarray],
    lo: float,
    hi: float,
    at_date: Callable[[np.ndarray, np.ndarray], np.ndarray] | None = None,
    n: int = GRID,
) -> float:
    """E[e^{-rT} payoff], ln(S/s0) on [lo, hi]: the mass outside is dropped at every
    date, which is how a barrier at lo or hi knocks out. `at_date(x, V)` acts at
    every date before the last (early exercise). Trapezoid in space, the transition
    density exact, the convolution by FFT."""
    x = np.linspace(lo, hi, n)
    dx = x[1] - x[0]
    w = np.full(n, dx)
    w[[0, -1]] = dx / 2.0
    v = payoff(s0 * np.exp(x))
    mu = r - q - 0.5 * vol * vol
    offsets = np.arange(-(n - 1), n) * dx
    previous = [0.0, *times[:-1]]
    kernels: dict[float, np.ndarray] = {}
    for i in range(len(times) - 1, -1, -1):
        dt = times[i] - previous[i]
        key = round(dt, 12)
        if key not in kernels:
            sd = vol * math.sqrt(dt)
            z = (offsets - mu * dt) / sd
            kernels[key] = (
                math.exp(-r * dt) * np.exp(-0.5 * z * z) / (sd * math.sqrt(2.0 * math.pi))
            )[::-1]
        v = fftconvolve(w * v, kernels[key])[n - 1 : 2 * n - 1]
        if at_date is not None and i > 0:
            v = at_date(x, v)
    return float(np.interp(0.0, x, v))


def _span(vol: float, t: float) -> float:
    return 10.0 * vol * math.sqrt(t)


def discrete_down_and_in_put(s0, k, h, r, q, vol, times) -> float:
    out = _backward(
        s0,
        r,
        q,
        vol,
        times,
        lambda s: np.maximum(k - s, 0.0),
        math.log(h / s0),
        _span(vol, times[-1]),
    )
    vanilla = black_scholes_price(
        option_type="put",
        spot=s0,
        strike=k,
        rate=r,
        dividend=q,
        vol=vol,
        maturity_years=times[-1],
    )
    return vanilla - out


def discrete_up_and_out_call(s0, k, h, r, q, vol, times) -> float:
    return _backward(
        s0,
        r,
        q,
        vol,
        times,
        lambda s: np.maximum(s - k, 0.0),
        -_span(vol, times[-1]),
        math.log(h / s0),
    )


def discrete_floating_lookback_call(s0, r, q, vol, times) -> float:
    """S_T - min(today, every date): e^{-qT} s0 - e^{-rT} E[min], with
    E[min] = integral over (0, s0) of P(min > y), each a survival by `_backward`."""
    t = times[-1]
    nodes, weights = np.polynomial.legendre.leggauss(24)
    expected_min = 0.0
    for a, b in ((0.0, 0.5), (0.5, 0.8), (0.8, 0.93), (0.93, 1.0)):
        for z, wt in zip(nodes, weights, strict=True):
            y = s0 * (a + (b - a) * (z + 1.0) / 2.0)
            survival = _backward(
                s0,
                0.0,
                q - r,
                vol,
                times,
                lambda s: np.ones_like(s),
                math.log(y / s0),
                _span(vol, t),
            )  # drift r - q, no discounting: a probability
            expected_min += wt * (b - a) / 2.0 * s0 * survival
    return math.exp(-q * t) * s0 - math.exp(-r * t) * expected_min


def bermudan_put(s0, k, r, q, vol, times) -> float:
    span = _span(vol, times[-1])
    return _backward(
        s0,
        r,
        q,
        vol,
        times,
        lambda s: np.maximum(k - s, 0.0),
        -span,
        span,
        at_date=lambda x, v: np.maximum(v, k - s0 * np.exp(x)),
    )


def _self_checks() -> None:
    """The quadrature against what is known before it prices anything."""
    s0, r, q, vol = 100.0, 0.03, 0.01, 0.2
    base = dict(spot=s0, rate=r, dividend=q, vol=vol, maturity_years=1.0)
    put = black_scholes_price(option_type="put", strike=100.0, **base)
    far = discrete_down_and_in_put(s0, 100.0, 1.0, r, q, vol, [0.5, 1.0])
    assert abs(far) < 1e-5, far  # no knock-in in reach: only the quadrature error
    europe = bermudan_put(s0, 100.0, -0.5, 0.0, vol, [1.0])
    assert (
        abs(
            europe
            - black_scholes_price(
                option_type="put",
                spot=s0,
                strike=100.0,
                rate=-0.5,
                dividend=0.0,
                vol=vol,
                maturity_years=1.0,
            )
        )
        < 1e-5
    )
    dense = list(np.linspace(1 / 20000, 1.0, 20000))
    m = 252
    daily = list(np.linspace(1 / m, 1.0, m))
    shift = BGK_BETA * vol * math.sqrt(1.0 / m)
    uo = discrete_up_and_out_call(s0, 100.0, 130.0, r, q, vol, daily)
    uo_bgk = barrier_price(
        option_type="call",
        barrier_type="UpAndOut",
        strike=100.0,
        barrier=130.0 * math.exp(shift),
        **base,
    )
    uo_dense = discrete_up_and_out_call(s0, 100.0, 130.0, r, q, vol, dense)
    uo_cont = barrier_price(
        option_type="call", barrier_type="UpAndOut", strike=100.0, barrier=130.0, **base
    )
    lb = discrete_floating_lookback_call(s0, r, q, vol, daily)
    c = BGK_BETA * vol * math.sqrt(1.0 / m)
    continuous = floating_lookback_call_price(**base)
    lb_bgk = math.exp(c) * continuous - (math.exp(c) - 1) * s0 * math.exp(-q)
    print(
        f"self-checks: BS put {put:.6f}; up-and-out daily {uo:.5f} vs BGK {uo_bgk:.5f}; "
        f"20000 dates {uo_dense:.5f} -> continuous {uo_cont:.5f}; "
        f"lookback daily {lb:.5f} vs BGK {lb_bgk:.5f}"
    )
    # BGK is asymptotic: 0.2 % off a daily up-and-out here, a sanity bound only.
    assert abs(uo - uo_bgk) < 1e-2 and abs(uo_dense - uo_cont) < 0.03
    assert abs(lb - lb_bgk) < 2e-2


# ------------------------------------------------------------------------- cases

FLAT = dict(spot=100.0, rate=0.03, dividend=0.01, local_vol=0.2)
#: Heston with almost no vol of variance and v0 = theta = 0.2^2: Black-Scholes at 20 %,
#: so that the Heston and SLV engines price path-dependent products against
#: Black-Scholes references (the difference is O(xi^2), below 1e-6 here).
FLAT_HESTON = dict(v0=0.04, kappa=1.0, theta=0.04, xi=1e-3, rho=0.0)
MODELS = ("black_scholes", "local_vol", "heston", "slv")
MODEL_NOTE = {
    "black_scholes": "Black-Scholes on typed inputs",
    "local_vol": "local vol, a flat 20 % surface (multilevel Monte Carlo, as on the site)",
    "heston": "Heston with xi = 1e-3, v0 = theta = 4 %: Black-Scholes at 20 %",
    "slv": "SLV, leverage 1 on that Heston",
}
QUICK = {
    ("european-call", "heston"),
    ("european-call", "local_vol"),
    ("down-and-in-put", "black_scholes"),
    ("up-and-out-call", "slv"),
    ("floating-lookback-call", "local_vol"),
    ("digital-call", "heston"),
    ("american-put", "black_scholes"),
}
#: ...and these, whatever their paths: Andersen's case I is where a lost QE scheme
#: shows (Euler there: +10 standard errors; on the 1-year cases, within the noise).
QUICK_IDS = {"prod_european-call_heston_andersen_case_i"}

HESTON_CASES = [
    # name, maturity, strike (% of spot), rate, dividend, parameters, published call
    (
        "andersen_case_i",
        10,
        1.0,
        0.0,
        0.0,
        dict(v0=0.04, kappa=0.5, theta=0.04, xi=1.0, rho=-0.9),
        13.08467014,
    ),
    (
        "andersen_case_ii",
        15,
        1.0,
        0.0,
        0.0,
        dict(v0=0.04, kappa=0.3, theta=0.04, xi=0.9, rho=-0.5),
        16.64922292,
    ),
    (
        "broadie_kaya",
        1,
        1.0,
        0.0319,
        0.0,
        dict(v0=0.010201, kappa=6.21, theta=0.019, xi=0.61, rho=-0.7),
        6.80611331,
    ),
    (
        "lewis_case_iv",
        1,
        1.2,
        0.01,
        0.02,
        dict(v0=0.04, kappa=4.0, theta=0.25, xi=1.0, rho=-0.5),
        9.02491348,
    ),
]
HESTON_SOURCE = (
    "Choi & Kwok (2023), arXiv 2301.02800, Table 1 (kbase): exact Heston calls of the "
    "cases of Andersen (2008), Broadie & Kaya (2006) and Lewis (2019); the closed form "
    "of Andersen (2008), Proposition 3, at the contract's own maturity"
)
LS_ROWS = [(36.0, 0.2, 4.478), (40.0, 0.2, 2.314), (44.0, 0.2, 1.110), (40.0, 0.4, 5.312)]


def _case(
    case_id: str,
    product: str,
    model: str,
    *,
    market: dict,
    terms: dict,
    maturity: float,
    price: float,
    abs_tol: float,
    source: str,
    maturity_years: float,
    tags: list[str],
    overrides: dict | None = None,
    note: str = "",
    timeout_s: int | None = None,
) -> str:
    import json

    inputs = {
        "valuation_date": VALUATION.isoformat(),
        "maturity": maturity,
        "terms": terms,
        "market": market,
        **({"overrides": overrides} if overrides else {}),
    }
    quick = ((product, model) in QUICK and not overrides) or case_id in QUICK_IDS
    mode = "quick" if quick else "standard"
    lines = [
        *(f"# {line}" for line in note.splitlines() if note),
        f"- id: {case_id}",
        "  family: golden",
        f"  mode: {mode}",
        *([f"  timeout_s: {timeout_s}"] if timeout_s is not None else []),
        f"  instrument: {product}",
        f"  model: {model}",
        "  method: production",
        "  engine: price_scripted_product",
        f"  inputs: {json.dumps(inputs)}",
        "  expected:",
        f"    price: {float(price)!r}",
        "  tolerance:",
        f"    abs: {abs_tol:.1e}",
        f"    std_errors: {STD_ERRORS}",
        "  family_params:",
        f"    maturity_years: {float(maturity_years)!r}",
        f'  source: "{source}"',
        f"  tags: [{', '.join(['production', model, *tags])}]",
    ]
    return "\n".join(lines) + "\n"


def black_scholes_family(root: Path) -> str:
    s0, r, q, vol = FLAT["spot"], FLAT["rate"], FLAT["dividend"], FLAT["local_vol"]
    hull = "Hull, Options, Futures, and Other Derivatives, 11th ed. (kbase)"
    quadrature = (
        "the contract's own dates: backward quadrature of the exact Black-Scholes "
        "density (benchmarks/golden/tools), checked against Hull §26.9 with the "
        "Broadie-Glasserman-Kou correction"
    )
    out = [
        "# The site's products under each model it offers, on a flat Black-Scholes market\n"
        "# (spot 100, rate 3 %, dividend 1 %, vol 20 %), against Black-Scholes references.\n"
        "# Every request is the Price page's own body for that product and model\n"
        "# (api/app/page_requests.json); only the market is the case's. Written by\n"
        "# benchmarks/golden/tools/production_references.py: do not edit by hand.\n"
    ]
    for model in MODELS:
        market = {**FLAT, **({"heston": FLAT_HESTON} if model in ("heston", "slv") else {})}
        note = f"{MODEL_NOTE[model]}."
        base = dict(spot=s0, rate=r, dividend=q, vol=vol, maturity_years=1.0)

        def add(
            product: str,
            terms: dict,
            price: float,
            abs_tol: float,
            source: str,
            tags: list[str],
            times: list[float],
            model: str = model,
            market: dict = market,
            note: str = note,
        ) -> None:
            out.append(
                _case(
                    f"prod_{product}_{model}_flat",
                    product,
                    model,
                    market=market,
                    terms=terms,
                    maturity=1,
                    price=price,
                    abs_tol=abs_tol,
                    source=source,
                    maturity_years=times[-1],
                    tags=tags,
                    note=note,
                )
            )

        t = contract_times(root, "european-call", {"strike": 1.0}, 1)
        add(
            "european-call",
            {"strike": 1.0},
            black_scholes_price(option_type="call", strike=100.0, **base),
            1e-6,
            f"{hull}, eq. 15.20",
            ["european", "call"],
            t,
        )
        add(
            "european-put",
            {"strike": 1.0},
            black_scholes_price(option_type="put", strike=100.0, **base),
            1e-6,
            f"{hull}, eq. 15.21",
            ["european", "put"],
            t,
        )
        add(
            "digital-call",
            {"strike": 1.0, "payout": 100},
            cash_or_nothing_price(option_type="call", strike=100.0, cash_amount=100.0, **base),
            1e-6,
            f"{hull}, §26.10",
            ["digital", "call"],
            t,
        )
        t = contract_times(root, "down-and-in-put", {"strike": 1.0, "barrier": 0.7}, 1)
        add(
            "down-and-in-put",
            {"strike": 1.0, "barrier": 0.7},
            discrete_down_and_in_put(s0, 100.0, 70.0, r, q, vol, t),
            1e-4,
            f"{hull} §26.9 on {len(t)} closes; {quadrature}",
            ["barrier", "put"],
            t,
        )
        t = contract_times(root, "up-and-out-call", {"strike": 1.0, "barrier": 1.3}, 1)
        add(
            "up-and-out-call",
            {"strike": 1.0, "barrier": 1.3},
            discrete_up_and_out_call(s0, 100.0, 130.0, r, q, vol, t),
            1e-4,
            f"{hull} §26.9 on {len(t)} closes; {quadrature}",
            ["barrier", "call"],
            t,
        )
        t = contract_times(root, "floating-lookback-call", {}, 1)
        add(
            "floating-lookback-call",
            {},
            discrete_floating_lookback_call(s0, r, q, vol, t),
            2e-4,
            f"{hull} §26.11 on {len(t)} closes; {quadrature}",
            ["lookback", "call"],
            t,
        )
    return "\n".join(out)


def american_family(root: Path) -> str:
    """Longstaff & Schwartz (2001), Table 1: K = 40, r = 6 %, no dividend, T = 1."""
    out = [
        "# The site's American put (exercise every week, priced by Longstaff-Schwartz)\n"
        "# on the market of Longstaff & Schwartz (2001), Table 1: K = 40, r = 6 %, no\n"
        "# dividend, T = 1 (kbase: longstaff-schwartz-2001-lsm). The reference is the\n"
        "# Bermudan put on the contract's 52 exercise dates, by quadrature; the paper's\n"
        "# finite-difference American (continuous exercise) is a little above it, and is\n"
        "# given beside it. LSM estimates its exercise rule, so it prices a little below\n"
        "# the true Bermudan: 1.5 cents on top of the noise, the gap the paper itself\n"
        "# measures between its LSM and finite-difference prices (up to 1.9 cents at T=1).\n"
        "# Written by benchmarks/golden/tools/production_references.py.\n"
    ]
    for s0, vol, fd in LS_ROWS:
        strike = 40.0 / s0
        terms = {"strike": strike}
        t = contract_times(root, "american-put", terms, 1)
        bermudan = bermudan_put(s0, 40.0, 0.06, 0.0, vol, t)
        for model in MODELS:
            market = {"spot": s0, "rate": 0.06, "dividend": 0.0, "local_vol": vol}
            if model in ("heston", "slv"):
                market["heston"] = dict(v0=vol * vol, kappa=1.0, theta=vol * vol, xi=1e-3, rho=0.0)
            out.append(
                _case(
                    f"prod_american-put_{model}_ls2001_S{int(s0)}_v{int(vol * 100)}",
                    "american-put",
                    model,
                    market=market,
                    terms=terms,
                    maturity=1,
                    price=bermudan,
                    abs_tol=0.015,
                    source=(
                        f"Longstaff & Schwartz (2001), Table 1 row S={s0:g}, sigma={vol:g}, T=1: "
                        f"American {fd} (FD); Bermudan on the contract's {len(t)} dates "
                        f"{bermudan:.4f} (quadrature)"
                    ),
                    maturity_years=t[-1],
                    tags=["american", "put", "lsm"],
                    note=f"{MODEL_NOTE[model].replace('20 %', f'{vol:.0%}')}.",
                )
            )
    return "\n".join(out)


#: The long-dated SLV cases do not fit a run's default per-call timeout (AgenticEnv#114).
#: Measured on the server (two V100s): case II takes 137 s alone, and a run of the whole
#: Heston file, the two of them included, took 252 s. 300 s is above both.
SLOW_SLV_TIMEOUT_S = 300
SLOW_SLV_NOTES = {
    "andersen_case_i": "Cost: not timed alone; the whole file takes 252 s on two V100s (AgenticEnv#114).",
    "andersen_case_ii": "Cost: 137 s alone, on two V100s (AgenticEnv#114).",
}


def heston_family(root: Path) -> str:
    out = [
        "# The site's vanillas and digital under Heston and SLV (leverage 1, so Heston),\n"
        "# on the parameter sets of the Heston literature, against their exact prices.\n"
        "# Request: the Price page's body; Heston priced by Andersen's QE scheme at the\n"
        "# site's steps a year. Long-dated cases (10 and 15 years) run 800,000 paths\n"
        "# instead of the page's 50,000, whose noise there (0.05 to 0.10) would hide a\n"
        "# bias of a few tenths of a percent. Written by\n"
        "# benchmarks/golden/tools/production_references.py.\n"
    ]
    for name, maturity, strike, r, q, h, published in HESTON_CASES:
        t_contract = contract_times(root, "european-call", {"strike": strike}, maturity)[-1]
        hp = dict(spot=100.0, rate=r, dividend=q, **h)
        oracle_published_t = heston_call_price(strike=100.0 * strike, maturity_years=maturity, **hp)
        assert abs(oracle_published_t - published) < 1e-6, (name, oracle_published_t, published)
        call = heston_call_price(strike=100.0 * strike, maturity_years=t_contract, **hp)
        put = call - 100.0 * math.exp(-q * t_contract) + 100.0 * strike * math.exp(-r * t_contract)
        digital = heston_cash_or_nothing_call_price(
            cash_amount=100.0, strike=100.0 * strike, maturity_years=t_contract, **hp
        )
        market = {"spot": 100.0, "rate": r, "dividend": q, "local_vol": 0.2, "heston": h}
        overrides = {"n_paths": 800000} if maturity > 5 else None
        when = (
            f"published {published} at T={maturity}"
            if abs(t_contract - maturity) < 1e-12
            else f"published {published} at T={maturity}; the contract's maturity is "
            f"{t_contract:.6f} (dates rolled to business days, leap days)"
        )
        for model in ("heston", "slv"):
            slow = model == "slv" and name in SLOW_SLV_NOTES
            out.append(
                _case(
                    f"prod_european-call_{model}_{name}",
                    "european-call",
                    model,
                    market=market,
                    terms={"strike": strike},
                    maturity=maturity,
                    price=call,
                    abs_tol=1e-6,
                    source=f"{HESTON_SOURCE}; {when}",
                    maturity_years=t_contract,
                    tags=["european", "call", "heston-literature"],
                    overrides=overrides,
                    note=SLOW_SLV_NOTES[name] if slow else "",
                    timeout_s=SLOW_SLV_TIMEOUT_S if slow else None,
                )
            )
            if maturity == 1:
                out.append(
                    _case(
                        f"prod_european-put_{model}_{name}",
                        "european-put",
                        model,
                        market=market,
                        terms={"strike": strike},
                        maturity=maturity,
                        price=put,
                        abs_tol=1e-6,
                        source=f"{HESTON_SOURCE}, by put-call parity; {when}",
                        maturity_years=t_contract,
                        tags=["european", "put", "heston-literature"],
                    )
                )
                out.append(
                    _case(
                        f"prod_digital-call_{model}_{name}",
                        "digital-call",
                        model,
                        market=market,
                        terms={"strike": strike, "payout": 100},
                        maturity=maturity,
                        price=digital,
                        abs_tol=1e-5,
                        source=f"{HESTON_SOURCE}: -100 dC/dK of that closed form",
                        maturity_years=t_contract,
                        tags=["digital", "call", "heston-literature"],
                    )
                )
    return "\n".join(out)


# ------------------------------------------------------------------ calibration

#: Heston markets the option chains are generated from: Cui, Rollin & Germano
#: (2017), Table 1 (kbase: heston-fast-calibration), the set their calibration must
#: recover; Broadie & Kaya (2006), fitted to S&P 500 options (Feller violated).
CHAIN_MARKETS = {
    "cui2017": dict(
        rate=0.02,
        dividend=0.0,
        heston=dict(v0=0.08, kappa=3.0, theta=0.10, xi=0.25, rho=-0.8),
        source="Cui, del Bano Rollin & Germano (2017), Full and fast calibration of the "
        "Heston model, Table 1 (kbase: heston-fast-calibration)",
    ),
    "broadie_kaya": dict(
        rate=0.0319,
        dividend=0.0,
        heston=dict(v0=0.010201, kappa=6.21, theta=0.019, xi=0.61, rho=-0.7),
        source="Broadie & Kaya (2006), S&P 500 fit, as tabulated by Choi & Kwok (2023), "
        "arXiv 2301.02800, Table 1 (kbase)",
    ),
}
#: Cui et al.'s maturities (30 to 360 days), then 18 months and 2 years.
CHAIN_DAYS = (30, 60, 90, 120, 150, 180, 252, 360, 540, 730)
#: Strikes in standard deviations of the long-run variance from the forward.
CHAIN_Z = (-2.5, -2.0, -1.5, -1.25, -1.0, -0.75, -0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0)
CHAIN_SPOT = 100.0
#: How far a calibrated model may reprice the chain: a tenth of a vol point, times
#: the option's vega. SPY's quoted spread is five to ten times that.
REPRICE_VOL_POINTS = 0.001
CALIBRATION_PRODUCTS = (
    ("european-call", 1.0, 1),
    ("european-call", 1.1, 1),
    ("european-put", 0.9, 1),
    ("european-call", 1.0, 0.5),
    ("european-put", 0.8, 0.5),
)
CALIBRATION_QUICK = {
    ("cui2017", "heston", "european-call", 1.0, 1),
    ("cui2017", "slv", "european-put", 0.8, 0.5),
}


def _forward_price(spot, k, r, q, t, h, is_call) -> float:
    call = heston_call_price(spot=spot, strike=k, rate=r, dividend=q, maturity_years=t, **h)
    return call if is_call else call - spot * math.exp(-q * t) + k * math.exp(-r * t)


def _implied_vol(price, spot, k, r, q, t, is_call) -> float:
    lo, hi = 1e-4, 5.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        p = black_scholes_price(
            option_type="call" if is_call else "put",
            spot=spot,
            strike=k,
            rate=r,
            dividend=q,
            vol=mid,
            maturity_years=t,
        )
        lo, hi = (mid, hi) if p < price else (lo, mid)
    return 0.5 * (lo + hi)


def _vega(spot, k, r, q, t, vol) -> float:
    d1 = (math.log(spot / k) + (r - q + 0.5 * vol * vol) * t) / (vol * math.sqrt(t))
    return (
        spot * math.exp(-q * t) * math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) * math.sqrt(t)
    )


def heston_chain(name: str) -> dict:
    """The options.chain_iv rows a data-ingest would store for this Heston market:
    out-of-the-money puts and calls, mid at the exact Heston price, a spread of 1 %
    of it (at least a cent), Black-76 vols by inversion, flat forwards and discounts."""
    m = CHAIN_MARKETS[name]
    r, q, h = m["rate"], m["dividend"], m["heston"]
    rows, expiries = [], []
    for days in CHAIN_DAYS:
        expiry = date.fromordinal(VALUATION.toordinal() + days)
        t = days / 365.0
        forward = CHAIN_SPOT * math.exp((r - q) * t)
        discount = math.exp(-r * t)
        expiries.append(
            dict(
                expiry=expiry.isoformat(),
                root="SYNTH",
                ttm=t,
                forward=forward,
                discount=discount,
                spot=CHAIN_SPOT,
                discount_source="parity",
            )
        )
        width = max(math.sqrt(h["theta"] * t), 0.05)
        for z in CHAIN_Z:
            k = forward * math.exp(z * width)
            is_call = k >= forward
            price = _forward_price(CHAIN_SPOT, k, r, q, t, h, is_call)
            if price < 1e-4:
                continue
            half = max(0.005 * price, 0.005)
            rows.append(
                dict(
                    expiry=expiry.isoformat(),
                    root="SYNTH",
                    option_type="call" if is_call else "put",
                    strike=k,
                    ttm=t,
                    bid=price - half,
                    ask=price + half,
                    mid=price,
                    exercise="european",
                    forward=forward,
                    discount=discount,
                    implied_vol=_implied_vol(price, CHAIN_SPOT, k, r, q, t, is_call),
                    log_moneyness=math.log(k / forward),
                    flags=0,
                )
            )
    return dict(valuation_date=VALUATION.isoformat(), spot=CHAIN_SPOT, rows=rows, expiries=expiries)


def calibration_family(root: Path, golden: Path) -> str:
    import json

    out = [
        "# The site's calibrations, end to end: an option chain generated from a Heston\n"
        "# market of the literature (benchmarks/golden/markets/*.json, exact prices) stands\n"
        "# in for the database, and the site cleans it, fits its eSSVI surface and Dupire\n"
        "# grid, fits Heston to that surface and SLV's leverage by particles, then prices\n"
        "# the Price page's request. Every calibrated model must reprice the chain's own\n"
        "# options (a tenth of a vol point times the vega, plus 4 standard errors), and the\n"
        "# Heston fit must recover the parameters the chain came from (5 %, rho +- 0.05,\n"
        "# fit error under a quarter of a vol point: the site refuses fits above 4).\n"
        "# Written by benchmarks/golden/tools/production_references.py.\n"
    ]
    (golden / "markets").mkdir(exist_ok=True)
    for name, m in CHAIN_MARKETS.items():
        chain = heston_chain(name)
        (golden / "markets" / f"{name}.json").write_text(json.dumps(chain, indent=0))
        r, q, h = m["rate"], m["dividend"], m["heston"]
        for product, strike, maturity in CALIBRATION_PRODUCTS:
            t = contract_times(root, product, {"strike": strike}, maturity)[-1]
            is_call = product == "european-call"
            k = CHAIN_SPOT * strike
            truth = _forward_price(CHAIN_SPOT, k, r, q, t, h, is_call)
            vega = _vega(
                CHAIN_SPOT, k, r, q, t, _implied_vol(truth, CHAIN_SPOT, k, r, q, t, is_call)
            )
            models = ("local_vol", "heston", "slv") + (("black_scholes",) if strike == 1.0 else ())
            for model in models:
                expected = {"price": truth}
                tolerance = {"abs": REPRICE_VOL_POINTS * vega, "std_errors": STD_ERRORS}
                if model == "heston":
                    for key, value in h.items():
                        expected[f"heston.{key}"] = value
                        tolerance[f"heston.{key}"] = 0.05 if key == "rho" else 0.05 * abs(value)
                    expected["heston.iv_rmse"] = 0.0
                    tolerance["heston.iv_rmse"] = 0.0025
                quick = (name, model, product, strike, maturity) in CALIBRATION_QUICK
                inputs = {
                    "valuation_date": VALUATION.isoformat(),
                    "maturity": maturity,
                    "terms": {"strike": strike},
                    "market": {"chain_file": f"markets/{name}.json"},
                }
                lines = [
                    f"- id: prod_calib_{name}_{product}_K{int(round(strike * 100))}_T{maturity}_{model}",
                    "  family: golden",
                    f"  mode: {'quick' if quick else 'standard'}",
                    f"  instrument: {product}",
                    f"  model: {model}",
                    "  method: production",
                    "  engine: price_scripted_product",
                    f"  inputs: {json.dumps(inputs)}",
                    "  expected:",
                    *(f"    {key}: {float(v)!r}" for key, v in expected.items()),
                    "  tolerance:",
                    *(f"    {key}: {float(v):.3g}" for key, v in tolerance.items()),
                    "  family_params:",
                    f"    maturity_years: {float(t)!r}",
                    f"  source: \"{m['source']}: exact Heston price of the chain's market "
                    f'(Andersen 2008, Prop. 3), vega {vega:.2f}"',
                    f"  tags: [production, calibration, {model}, {name}]",
                ]
                out.append("\n".join(lines) + "\n")
    return "\n".join(out)


def main() -> None:
    root = Path(sys.argv[1]).expanduser()
    golden = HERE.parent
    if sys.argv[2:] == ["calibration"]:
        (golden / "production_calibration.yaml").write_text(calibration_family(root, golden))
        print("written")
        return
    _self_checks()
    (golden / "production_heston.yaml").write_text(heston_family(root))
    (golden / "production_black_scholes.yaml").write_text(black_scholes_family(root))
    (golden / "production_american.yaml").write_text(american_family(root))
    (golden / "production_calibration.yaml").write_text(calibration_family(root, golden))
    print("written")


if __name__ == "__main__":
    main()
