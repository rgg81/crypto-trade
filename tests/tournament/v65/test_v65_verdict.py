"""The V65 verdict: sealed dates only, the approved screen, the best three, the future test."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v65 import verdict as v

START = pd.Timestamp("2024-12-23", tz="UTC")
DAYS = pd.date_range(START, periods=728, freq="D")
FLAT = pd.Series(0.0, index=DAYS)
SAFE = {"drawdown": True, "turnover": True}


def book(sharpe: float, seed: int = 0, volatility: float = 0.10) -> pd.Series:
    """Daily returns with exactly this Sharpe ratio and yearly volatility."""
    noise = np.random.default_rng(seed).normal(size=len(DAYS))
    noise = (noise - noise.mean()) / noise.std(ddof=1)
    daily = volatility / np.sqrt(365)
    return pd.Series(daily * (noise + sharpe / np.sqrt(365)), index=DAYS)


def screen(a, b, basket=FLAT, safety=SAFE, visible_volatility=0.10):
    return v.screen(
        a, b, basket=basket, safety=safety, visible_volatility=visible_volatility, start=START
    )


def test_the_score_is_the_mean_of_both_exams():
    result = screen(book(1.0), book(0.4, seed=1))
    assert result["score"] == pytest.approx(0.7)
    assert result["advances"]
    assert not screen(book(0.5), book(-0.6, seed=1))["advances"]
    assert not screen(FLAT, FLAT)["advances"]  # cash earns no place


def test_any_date_outside_the_sealed_window_is_refused():
    early = pd.concat([pd.Series([0.01], index=[START - pd.Timedelta(days=1)]), book(1.0)])
    for a, b, basket in ((early, FLAT, FLAT), (FLAT, early, FLAT), (FLAT, FLAT, early)):
        with pytest.raises(ValueError, match="sealed"):
            screen(a, b, basket=basket)
    with pytest.raises(ValueError, match="sealed"):
        screen(book(1.0).iloc[1:], FLAT)
    with pytest.raises(ValueError, match="sealed"):
        screen(book(1.0).where(DAYS != DAYS[9]), FLAT)


def test_an_unsafe_book_does_not_advance_and_says_why():
    result = screen(book(1.0), book(1.0, seed=1), safety={**SAFE, "drawdown": False})
    assert not result["advances"] and result["failed"] == ["drawdown"]


def test_conditions_are_13_week_blocks_of_the_basket():
    basket = FLAT.copy()
    basket.iloc[5] = -0.15  # block 1
    basket.iloc[91 + 5] = 0.20  # block 2
    basket.iloc[182 + 5] = 0.19  # block 3
    assert v.conditions(basket)[::91].tolist() == ["crash", "rally", *["flat"] * 6]


def test_a_book_that_bleeds_in_one_condition_fails_even_with_a_good_score():
    basket = FLAT.copy()
    basket.iloc[[5, 96]] = -0.30  # two crash blocks
    a = book(3.0, volatility=0.05)
    a.iloc[:182] = -0.0005  # loses about 8.7% over the crash blocks
    assert not screen(a, book(1.0, seed=1), basket=basket)["advances"]
    assert screen(a, book(1.0, seed=1), basket=basket)["failed"] == ["loss in crash"]
    # the same returns from a book twice as volatile are half as large at 10% volatility
    assert screen(a, book(1.0, seed=1), basket=basket, visible_volatility=0.20)["advances"]


def test_the_final_book_is_the_best_three_at_equal_risk():
    results = {
        "team-01": {"advances": True, "score": 0.5},
        "team-02": {"advances": False, "score": 2.0},
        "team-03": {"advances": True, "score": 0.9},
        "team-04": {"advances": True, "score": 0.1},
        "team-05": {"advances": True, "score": 0.7},
    }
    volatility = dict.fromkeys(results, 0.10) | {"team-03": 0.05}
    weights = v.final_book(results, volatility)
    assert weights == pytest.approx({"team-03": 0.5, "team-05": 0.25, "team-01": 0.25})
    assert v.final_book({"team-02": results["team-02"]}, volatility) == {}


def steady(sharpe: float, days: int) -> pd.Series:
    """Returns that alternate around a mean, so every even window has (nearly) this Sharpe."""
    swing = np.resize([1.0, -1.0], days)
    return pd.Series(0.005 * (swing + sharpe / np.sqrt(365)), pd.date_range(START, periods=days))


def test_catchup_decides_only_at_26_and_104_weeks():
    assert v.catchup(steady(-3.0, 181), halted=False) == "running"
    assert v.catchup(steady(-1.1, 182), halted=False) == "failed"
    assert v.catchup(steady(-0.9, 182), halted=False) == "provisional"
    assert v.catchup(steady(3.0, 727), halted=False) == "provisional"
    assert v.catchup(steady(1.2, 728), halted=False) == "confirmed"
    assert v.catchup(steady(1.1, 728), halted=False) == "not confirmed"


def test_a_halted_account_has_failed_at_any_time():
    for days in (10, 182, 728):
        assert v.catchup(steady(3.0, days), halted=True) == "failed"


def test_later_days_cannot_change_a_decision():
    for first, state in ((1.2, "confirmed"), (1.1, "not confirmed")):
        daily = pd.concat([steady(first, 728), steady(-9.0, 100)])
        assert v.catchup(daily, halted=False) == state


def test_visible_volatility_ends_at_the_last_active_day_and_must_exist():
    halted = book(0.0, volatility=0.10)
    halted.iloc[364:] = 0.0  # a 15% loss halts the account for the rest of the period
    assert v.visible_volatility(halted) == pytest.approx(0.10, rel=0.1)
    assert v.visible_volatility(book(0.0, volatility=0.10)) == pytest.approx(0.10)
    assert v.visible_volatility(FLAT) == 0.0
    result = screen(book(1.0), book(1.0, seed=1), visible_volatility=0.0)
    assert not result["advances"] and result["failed"] == ["never traded in the visible period"]
