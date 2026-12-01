"""Closed-form pricing formulas used only as an *independent cross-reference* when a
golden value is first frozen (WP09 §3.1, §12). Never the system under test, never
imported by `qmharness.checks.*` at runtime — each formula cites its source in a
one-line comment (blueprint/10-TARGET-REPO.md rule R5)."""

from __future__ import annotations

import math


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes_price(
    *,
    option_type: str,
    spot: float,
    strike: float,
    rate: float,
    dividend: float,
    vol: float,
    maturity_years: float,
) -> float:
    """Closed-form Black-Scholes-Merton price. Source: Hull, *Options, Futures, and
    Other Derivatives*, 11th ed., eq. 15.20-15.21 (with a continuous dividend yield)."""
    if maturity_years <= 0.0 or vol <= 0.0:
        intrinsic = spot * math.exp(-dividend * maturity_years) - strike * math.exp(
            -rate * maturity_years
        )
        return max(intrinsic, 0.0) if option_type == "call" else max(-intrinsic, 0.0)
    d1 = (math.log(spot / strike) + (rate - dividend + 0.5 * vol * vol) * maturity_years) / (
        vol * math.sqrt(maturity_years)
    )
    d2 = d1 - vol * math.sqrt(maturity_years)
    disc_spot = spot * math.exp(-dividend * maturity_years)
    disc_strike = strike * math.exp(-rate * maturity_years)
    if option_type == "call":
        return disc_spot * _norm_cdf(d1) - disc_strike * _norm_cdf(d2)
    return disc_strike * _norm_cdf(-d2) - disc_spot * _norm_cdf(-d1)


def cash_or_nothing_price(
    *,
    option_type: str,
    spot: float,
    strike: float,
    rate: float,
    dividend: float,
    vol: float,
    maturity_years: float,
    cash_amount: float = 1.0,
) -> float:
    """Pays `cash_amount` if the option ends in the money. Source: Hull, 11th ed.,
    §26.10: Q e^{-rT} N(d2) for the call, Q e^{-rT} N(-d2) for the put."""
    d2 = (math.log(spot / strike) + (rate - dividend - 0.5 * vol * vol) * maturity_years) / (
        vol * math.sqrt(maturity_years)
    )
    sign = 1.0 if option_type == "call" else -1.0
    return cash_amount * math.exp(-rate * maturity_years) * _norm_cdf(sign * d2)


def barrier_price(
    *,
    option_type: str,
    barrier_type: str,
    spot: float,
    strike: float,
    barrier: float,
    rate: float,
    dividend: float,
    vol: float,
    maturity_years: float,
) -> float:
    """Continuously monitored single-barrier option, no rebate. Source: Hull, 11th ed.,
    §26.9 (Merton 1973, Reiner-Rubinstein 1991). `barrier_type` is one of `DownAndIn`,
    `DownAndOut`, `UpAndIn`, `UpAndOut`; the spot must be on the live side."""
    down = barrier_type.startswith("Down")
    if (down and spot <= barrier) or (not down and spot >= barrier):
        raise ValueError("the spot is already through the barrier")
    s, k, h, t, q, r = spot, strike, barrier, maturity_years, dividend, rate
    vol_t = vol * math.sqrt(t)
    lam = (r - q + 0.5 * vol * vol) / (vol * vol)
    y = math.log(h * h / (s * k)) / vol_t + lam * vol_t
    x1 = math.log(s / h) / vol_t + lam * vol_t
    y1 = math.log(h / s) / vol_t + lam * vol_t
    sq, kr = s * math.exp(-q * t), k * math.exp(-r * t)
    ha, hb = (h / s) ** (2.0 * lam), (h / s) ** (2.0 * lam - 2.0)
    n = _norm_cdf
    vanilla = black_scholes_price(
        option_type=option_type,
        spot=s,
        strike=k,
        rate=r,
        dividend=q,
        vol=vol,
        maturity_years=t,
    )
    knock_in: float
    if option_type == "call" and down:
        if h <= k:
            knock_in = sq * ha * n(y) - kr * hb * n(y - vol_t)
        else:
            knock_out = sq * n(x1) - kr * n(x1 - vol_t) - sq * ha * n(y1) + kr * hb * n(y1 - vol_t)
            knock_in = vanilla - knock_out
    elif option_type == "call":
        if h <= k:
            knock_in = vanilla
        else:
            knock_in = (
                sq * n(x1)
                - kr * n(x1 - vol_t)
                - sq * ha * (n(-y) - n(-y1))
                + kr * hb * (n(-y + vol_t) - n(-y1 + vol_t))
            )
    elif down:
        if h >= k:
            knock_in = vanilla
        else:
            knock_in = (
                -sq * n(-x1)
                + kr * n(-x1 + vol_t)
                + sq * ha * (n(y) - n(y1))
                - kr * hb * (n(y - vol_t) - n(y1 - vol_t))
            )
    elif h >= k:
        knock_in = -sq * ha * n(-y) + kr * hb * n(-y + vol_t)
    else:
        knock_out = -sq * n(-x1) + kr * n(-x1 + vol_t) + sq * ha * n(-y1) - kr * hb * n(-y1 + vol_t)
        knock_in = vanilla - knock_out
    return knock_in if barrier_type.endswith("In") else vanilla - knock_in
