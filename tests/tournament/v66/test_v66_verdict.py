"""The verdict: only skill that V65's book and the market do not explain counts."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v66 import verdict as v

DAYS = pd.date_range("2022-04-04", periods=1722, tz="UTC")
RNG = np.random.default_rng(1)
SAFE = {"valid replay": True, "drawdown": True}


def noise(days=DAYS):
    x = RNG.normal(size=len(days))
    return pd.Series((x - x.mean()) / x.std(ddof=1), days)


def returns(sharpe, days=DAYS):
    return (noise(days) + sharpe / 365**0.5) * 0.10 / 365**0.5


COMMON = pd.DataFrame({"v65": returns(1.5), "market": returns(0.5) * 7})


def test_a_copy_of_the_shared_bet_has_no_unique_sharpe():
    copy = COMMON["v65"] * 0.8 + COMMON["market"] * 0.02
    assert v.sharpe(copy) > 1
    assert abs(v.unique(copy, COMMON)) < 1e-6


def test_what_is_left_after_the_shared_bet_is_measured():
    own = returns(1.0)
    assert v.unique(own + COMMON["v65"], COMMON) == pytest.approx(1.0, abs=0.15)
    assert v.unique(own - 2 * COMMON["v65"], COMMON) == pytest.approx(1.0, abs=0.15)
    assert v.unique(own * 0, COMMON) == 0.0


def test_the_common_series_must_cover_the_same_days():
    with pytest.raises(ValueError, match="exactly"):
        v.unique(returns(1.0), COMMON.iloc[1:])
    with pytest.raises(ValueError, match="exactly"):
        v.unique(returns(1.0), COMMON.where(COMMON["v65"] > -0.005))


def test_a_book_joins_only_if_it_is_safe_and_both_ratios_are_positive():
    good = returns(1.0)
    assert v.joins(good, COMMON, SAFE)["joins"]
    assert v.joins(good, COMMON, SAFE | {"drawdown": False})["failed"] == ["drawdown"]
    assert v.joins(-good, COMMON, SAFE)["failed"] == ["sharpe", "unique"]
    borrowed = COMMON["v65"] * 2 - returns(1.0)
    assert v.joins(borrowed, COMMON, SAFE)["failed"] == ["unique"]


def test_risk_is_shared_by_unique_sharpe():
    results = {
        "a": {"joins": True, "unique": 0.9},
        "b": {"joins": True, "unique": 0.3},
        "c": {"joins": False, "unique": 2.0},
        "idle": {"joins": True, "unique": 0.5},
    }
    shares = v.final_book(results, {"a": 0.10, "b": 0.05, "c": 0.1, "idle": 0.0})
    assert shares == pytest.approx({"a": 0.6, "b": 0.4})  # risks 0.06 and 0.02: three to one
    assert v.final_book({"c": results["c"]}, {"c": 0.1}) == {}


ERA = pd.date_range("2018-05-07", periods=784, tz="UTC")


def hourly(daily):
    """Equity whose day's return is earned in its first hour."""

    hours = pd.date_range(ERA[0], periods=len(ERA) * 24 + 1, freq="h")[1:]
    path = (1 + daily).cumprod().to_numpy()
    return pd.Series(np.repeat(path, 24), hours)


def basket(*blocks):
    first = np.arange(len(ERA)) % 91 == 0
    kinds = np.resize(np.repeat(blocks, 91), len(ERA))
    return pd.Series(np.where(first, kinds, 0.0), ERA)


MIXED = basket(-0.2, 0.0, 0.25)


def test_a_strong_book_is_proven_and_a_weak_one_only_positive():
    good, weak = returns(2.0, ERA), returns(0.5, ERA)
    found = v.proof(hourly(good), MIXED, volatility=0.10)
    assert found["verdict"] == "proven there" and found["failed"] == []
    assert found["sharpe"] == pytest.approx(2.0, abs=1e-6)
    assert found["daily"] == pytest.approx(good.tolist())
    assert found["t_value"] == pytest.approx(2.0 * (784 / 365) ** 0.5)
    found = v.proof(hourly(weak), MIXED, volatility=0.10)
    assert found["verdict"] == "positive" and "confidence" in found["failed"]
    assert v.proof(hourly(-weak), MIXED, volatility=0.10)["verdict"] == "failed"


def test_a_good_book_that_loses_in_crashes_is_not_proven():
    crash = v.conditions(MIXED) == "crash"
    daily = returns(3.0, ERA) - 0.0008 * crash
    daily += 0.0008 * crash.mean() / (1 - crash.mean()) * ~crash * 2
    found = v.proof(hourly(daily), MIXED, volatility=0.10)
    assert found["t_value"] > 1.645 or found["conditions"]["crash"] < 0
    lost = returns(0.0, ERA).where(~crash, -0.0004) + 0.0009 * ~crash
    found = v.proof(hourly(lost), MIXED, volatility=0.10)
    assert found["verdict"] == "positive" and "loss in crash" in found["failed"]


def test_losses_are_measured_at_ten_percent_volatility():
    daily = returns(2.0, ERA)
    daily.iloc[100:110] = -0.008  # 7.7% down on a book of 5% volatility: 15% at 10%
    small = v.proof(hourly(daily), MIXED, volatility=0.10)
    scaled = v.proof(hourly(daily), MIXED, volatility=0.05)
    assert "drawdown" not in small["failed"] and "drawdown" in scaled["failed"]


def test_the_equity_must_cover_the_whole_era():
    with pytest.raises(ValueError, match="must end"):
        v.proof(hourly(returns(1.0, ERA)).iloc[:-24], MIXED, volatility=0.10)
    with pytest.raises(ValueError, match="traded before"):
        v.proof(hourly(returns(1.0, ERA)), MIXED, volatility=0.0)


def test_members_keep_their_own_share_of_the_money():
    a, b = hourly(returns(2.0, ERA)), hourly(returns(-1.0, ERA))
    both = v.combine({"a": a, "b": b, "other": b * 9}, {"a": 0.75, "b": 0.25})
    assert both.iloc[-1] == pytest.approx(0.75 * a.iloc[-1] + 0.25 * b.iloc[-1])
