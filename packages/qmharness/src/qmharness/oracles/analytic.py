"""Closed-form pricing formulas used only as an *independent cross-reference* when a
golden value is first frozen (WP09 §3.1, §12). Never the system under test, never
imported by `qmharness.checks.*` at runtime — each formula cites its source in a
one-line comment (blueprint/10-TARGET-REPO.md rule R5)."""

from __future__ import annotations

import cmath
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


def floating_lookback_call_price(
    *, spot: float, rate: float, dividend: float, vol: float, maturity_years: float
) -> float:
    """Newly issued floating-strike lookback call (pays S_T - min S_t, the minimum
    observed continuously from today, so S_min = spot). Source: Hull, 11th ed., §26.11
    (Goldman, Sosin & Gatto 1979). Needs rate != dividend."""
    s, r, q, t = spot, rate, dividend, maturity_years
    if abs(r - q) < 1e-12:
        raise ValueError("the formula divides by rate - dividend")
    vol_t = vol * math.sqrt(t)
    a1 = ((r - q + 0.5 * vol * vol) * t) / vol_t
    a2 = a1 - vol_t
    a3 = ((-r + q + 0.5 * vol * vol) * t) / vol_t
    y1 = 0.0  # -2 (r - q - sigma^2 / 2) ln(S0 / S_min) / sigma^2, with S_min = S0
    k = vol * vol / (2.0 * (r - q))
    sq = s * math.exp(-q * t)
    return (
        sq * _norm_cdf(a1)
        - sq * k * _norm_cdf(-a1)
        - s * math.exp(-r * t) * (_norm_cdf(a2) - k * math.exp(y1) * _norm_cdf(-a3))
    )


# ---------------------------------------------------------------------------- Heston


def _heston_integrand(
    k: float, x: float, t: float, v0: float, kappa: float, theta: float, xi: float, rho: float
) -> float:
    kh = kappa - rho * xi / 2.0
    root = cmath.sqrt(
        k * k * xi * xi * (1.0 - rho * rho) + 2j * k * xi * rho * kh + kh * kh + xi * xi / 4.0
    )
    d_plus = root - (1j * k * rho * xi + kh)
    d_minus = root + (1j * k * rho * xi + kh)
    e = cmath.exp(-root * t)
    h1 = -(kappa * theta / (xi * xi)) * (
        d_plus * t + 2.0 * cmath.log((d_minus + d_plus * e) / (2.0 * root))
    )
    h2 = (1.0 - e) / (d_minus + d_plus * e)
    value = cmath.exp((0.5 - 1j * k) * x + h1 - (k * k + 0.25) * h2 * v0) / (k * k + 0.25)
    return value.real


def _gauss_legendre(n: int) -> tuple[list[float], list[float]]:
    nodes, weights = [], []
    for i in range(1, n + 1):
        z = math.cos(math.pi * (i - 0.25) / (n + 0.5))
        dp = 1.0
        for _ in range(100):
            p0, p1 = 1.0, z
            for j in range(2, n + 1):
                p0, p1 = p1, ((2 * j - 1) * z * p1 - (j - 1) * p0) / j
            dp = n * (z * p1 - p0) / (z * z - 1.0)
            step = p1 / dp
            z -= step
            if abs(step) < 1e-15:
                break
        nodes.append(z)
        weights.append(2.0 / ((1.0 - z * z) * dp * dp))
    return nodes, weights


_GL_NODES, _GL_WEIGHTS = _gauss_legendre(64)


def heston_call_price(
    *,
    spot: float,
    strike: float,
    rate: float,
    dividend: float,
    maturity_years: float,
    v0: float,
    kappa: float,
    theta: float,
    xi: float,
    rho: float,
) -> float:
    """European call under Heston. Source: Andersen (2008), "Efficient Simulation of
    the Heston Stochastic Volatility Model", Proposition 3 (kbase:
    andersen-2008-heston-qe), on the forward S e^{(r-q)T}, discounted at r. The real
    part of the integrand is even in k: twice the integral over [0, inf), by 64-point
    Gauss-Legendre on panels of growing width until a panel adds less than 1e-16."""
    t = maturity_years
    forward = spot * math.exp((rate - dividend) * t)
    x = math.log(forward / strike)
    total, a, width = 0.0, 0.0, 0.5
    while a < 1e5:
        half, mid = width / 2.0, a + width / 2.0
        piece = half * sum(
            w * _heston_integrand(mid + half * z, x, t, v0, kappa, theta, xi, rho)
            for z, w in zip(_GL_NODES, _GL_WEIGHTS, strict=True)
        )
        total += piece
        a += width
        width = min(width * 1.5, 50.0)
        if a > 5.0 and abs(piece) < 1e-16:
            break
    undiscounted = forward - strike / math.pi * total
    return math.exp(-rate * t) * undiscounted


def heston_cash_or_nothing_call_price(
    *, cash_amount: float, strike: float, **heston: float
) -> float:
    """Pays `cash_amount` if S_T > K under Heston: -Q dC/dK, the call's strike
    derivative by a central difference (step 1e-4 K; the call is accurate to 1e-9)."""
    h = 1e-4 * strike
    up = heston_call_price(strike=strike + h, **heston)
    down = heston_call_price(strike=strike - h, **heston)
    return -cash_amount * (up - down) / (2.0 * h)
