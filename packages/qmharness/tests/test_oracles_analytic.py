from __future__ import annotations

import math

import pytest
from qmharness.oracles.analytic import (
    barrier_price,
    black_scholes_price,
    cash_or_nothing_price,
    floating_lookback_call_price,
    heston_call_price,
    heston_cash_or_nothing_call_price,
)


def test_black_scholes_call_atm_matches_known_value() -> None:
    # Known reference value for this parameter set (Hull 11th ed. eq. 15.20, S=K=100,
    # r=0.03, q=0.0, vol=0.20, T=1.0) -- cross-checked independently, see benchmarks/golden.
    price = black_scholes_price(
        option_type="call",
        spot=100.0,
        strike=100.0,
        rate=0.03,
        dividend=0.0,
        vol=0.20,
        maturity_years=1.0,
    )
    assert abs(price - 9.4134) < 1.0e-4


def test_black_scholes_put_call_parity_holds_exactly() -> None:
    kwargs = dict(spot=100.0, strike=95.0, rate=0.02, dividend=0.01, vol=0.25, maturity_years=0.5)
    call = black_scholes_price(option_type="call", **kwargs)
    put = black_scholes_price(option_type="put", **kwargs)
    import math

    lhs = call - put
    rhs = kwargs["spot"] * math.exp(-kwargs["dividend"] * kwargs["maturity_years"]) - kwargs[
        "strike"
    ] * math.exp(-kwargs["rate"] * kwargs["maturity_years"])
    assert abs(lhs - rhs) < 1.0e-10


def test_black_scholes_zero_vol_is_discounted_intrinsic() -> None:
    price = black_scholes_price(
        option_type="call",
        spot=110.0,
        strike=100.0,
        rate=0.03,
        dividend=0.0,
        vol=1.0e-9,
        maturity_years=1.0,
    )
    import math

    expected = 110.0 - 100.0 * math.exp(-0.03)
    assert abs(price - expected) < 1.0e-6


_BARRIER = dict(spot=50.0, rate=0.1, dividend=0.02, vol=0.3, maturity_years=0.75)


@pytest.mark.parametrize(
    ("option_type", "barrier", "strike"),
    [
        ("call", 45.0, 50.0),
        ("call", 45.0, 40.0),
        ("call", 60.0, 50.0),
        ("call", 60.0, 65.0),
        ("put", 45.0, 50.0),
        ("put", 45.0, 40.0),
        ("put", 60.0, 50.0),
        ("put", 60.0, 65.0),
    ],
)
def test_barrier_in_plus_out_is_the_vanilla(
    option_type: str, barrier: float, strike: float
) -> None:
    side = "Down" if barrier < 50.0 else "Up"
    knock_in, knock_out = (
        barrier_price(
            option_type=option_type,
            barrier_type=f"{side}And{kind}",
            strike=strike,
            barrier=barrier,
            **_BARRIER,
        )
        for kind in ("In", "Out")
    )
    vanilla = black_scholes_price(option_type=option_type, strike=strike, **_BARRIER)

    assert knock_in >= 0.0 and knock_out >= 0.0
    assert knock_in + knock_out == pytest.approx(vanilla, abs=1e-12)


def test_barrier_matches_hull_static_replication_example() -> None:
    # Hull 11e §26.17: S = K = 50, H = 60, r = 10 %, sigma = 30 %, T = 0.75.
    price = barrier_price(
        option_type="call",
        barrier_type="UpAndOut",
        spot=50.0,
        strike=50.0,
        barrier=60.0,
        rate=0.1,
        dividend=0.0,
        vol=0.3,
        maturity_years=0.75,
    )

    assert price == pytest.approx(0.31, abs=5e-3)


def test_a_far_barrier_leaves_the_vanilla() -> None:
    out = barrier_price(
        option_type="put", barrier_type="DownAndOut", strike=55.0, barrier=1.0, **_BARRIER
    )

    assert out == pytest.approx(
        black_scholes_price(option_type="put", strike=55.0, **_BARRIER), abs=1e-10
    )


def test_an_up_and_out_call_struck_above_its_barrier_is_worthless() -> None:
    out = barrier_price(
        option_type="call", barrier_type="UpAndOut", strike=65.0, barrier=60.0, **_BARRIER
    )

    assert out == pytest.approx(0.0, abs=1e-12)


def test_spot_through_the_barrier_is_refused() -> None:
    with pytest.raises(ValueError):
        barrier_price(
            option_type="call", barrier_type="DownAndOut", strike=50.0, barrier=55.0, **_BARRIER
        )


def test_cash_or_nothing_call_plus_put_is_the_discounted_cash() -> None:
    kwargs = dict(spot=50.0, strike=52.0, rate=0.05, dividend=0.01, vol=0.25, maturity_years=0.5)
    call = cash_or_nothing_price(option_type="call", cash_amount=10.0, **kwargs)
    put = cash_or_nothing_price(option_type="put", cash_amount=10.0, **kwargs)

    assert call + put == pytest.approx(10.0 * math.exp(-0.05 * 0.5), abs=1e-12)


@pytest.mark.parametrize(
    ("maturity", "strike", "rate", "dividend", "params", "published"),
    [
        (10, 100.0, 0.0, 0.0, (0.04, 0.5, 0.04, 1.0, -0.9), 13.08467014),
        (15, 100.0, 0.0, 0.0, (0.04, 0.3, 0.04, 0.9, -0.5), 16.64922292),
        (1, 100.0, 0.0319, 0.0, (0.010201, 6.21, 0.019, 0.61, -0.7), 6.80611331),
        (1, 120.0, 0.01, 0.02, (0.04, 4.0, 0.25, 1.0, -0.5), 9.02491348),
    ],
)
def test_heston_call_matches_the_published_exact_prices(
    maturity: float,
    strike: float,
    rate: float,
    dividend: float,
    params: tuple[float, ...],
    published: float,
) -> None:
    # Choi & Kwok (2023), arXiv 2301.02800, Table 1: Andersen's cases I and II,
    # Broadie & Kaya, Lewis's case IV; S = 100, 8 decimals.
    v0, kappa, theta, xi, rho = params
    price = heston_call_price(
        spot=100.0,
        strike=strike,
        rate=rate,
        dividend=dividend,
        maturity_years=maturity,
        v0=v0,
        kappa=kappa,
        theta=theta,
        xi=xi,
        rho=rho,
    )

    assert price == pytest.approx(published, abs=1e-7)


def test_heston_without_vol_of_variance_is_black_scholes() -> None:
    market = dict(spot=100.0, rate=0.03, dividend=0.01, maturity_years=1.0)
    heston = dict(v0=0.04, kappa=1.0, theta=0.04, xi=1e-4, rho=0.0)

    call = heston_call_price(strike=110.0, **market, **heston)
    digital = heston_cash_or_nothing_call_price(cash_amount=100.0, strike=110.0, **market, **heston)

    assert call == pytest.approx(
        black_scholes_price(option_type="call", strike=110.0, vol=0.2, **market), abs=1e-6
    )
    assert digital == pytest.approx(
        cash_or_nothing_price(
            option_type="call", strike=110.0, vol=0.2, cash_amount=100.0, **market
        ),
        abs=1e-5,
    )


def test_floating_lookback_call_matches_hull_example_26_2() -> None:
    # Hull 11e, Example 26.2: S = 50, sigma = 40 %, r = 10 %, T = 3 months -> 8.04.
    price = floating_lookback_call_price(
        spot=50.0, rate=0.1, dividend=0.0, vol=0.4, maturity_years=0.25
    )

    assert price == pytest.approx(8.04, abs=5e-3)
