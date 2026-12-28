"""The calendar, the data and the verdict."""

from __future__ import annotations

import copy

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v68 import data, exam
from crypto_trade.tournament.v68 import design as d
from crypto_trade.tournament.v68 import verdict as v

RNG = np.random.default_rng(1)
SAFE = {"valid replay": True, "drawdown": True}


@pytest.mark.parametrize(
    ("part", "period", "reason"),
    [
        ("futures", ("2021-01-18", "2024-07-01"), "before the holdout"),
        ("catchup", ("2026-06-22", "2026-12-28"), "maturity gap"),
        # V67's own calendar: the catchup starts on the holdout's end. V68 law V4 refuses it.
        ("catchup", ("2026-06-29", "2026-12-28"), "maturity gap"),
        ("spot", ("2018-05-07", "2021-01-25"), "follow the spot"),
    ],
)
def test_a_calendar_that_touches_a_hidden_period_is_refused(part, period, reason):
    value = copy.deepcopy(d.load())
    value["calendar"][part] = dict(zip(("start", "end"), (f"{x}T00:00:00Z" for x in period)))
    with pytest.raises(ValueError, match=reason):
        d.check(value)


@pytest.mark.skipif(not (d.HOME / "FROZEN.json").exists(), reason="not frozen yet")
def test_the_law_is_as_frozen():
    assert d.changed_since_freeze() == []


def test_the_calendar_tripwire_is_green():
    import subprocess
    import sys

    lint = d.ROOT / "tools/v68_lint_design.py"
    found = subprocess.run(
        [sys.executable, str(lint), "--selftest"], capture_output=True, text=True
    )
    assert found.returncode == 0, found.stdout + found.stderr
    design = subprocess.run(
        [sys.executable, str(lint), str(d.HOME / "design.json")], capture_output=True, text=True
    )
    assert design.returncode == 0, design.stdout + design.stderr


def test_an_hour_missing_everywhere_is_no_volume_but_one_coins_gap_stays():
    volume = np.array([[1.0, 2.0, np.nan], [np.nan] * 3, [1.0, np.nan, 3.0]])
    found = data.bridged(volume)
    np.testing.assert_array_equal(found[1], [0.0, 0.0, np.nan])
    np.testing.assert_array_equal(found[[0, 2]], volume[[0, 2]])
    assert np.isnan(volume[1]).all()  # the input is untouched


@pytest.mark.skipif(
    not (repo.generations_root() / d.store_id("futures")).is_dir(), reason="needs the shared data"
)
def test_every_graded_week_has_forty_coins():
    for part, market in d.MARKET.items():
        start, end = d.interval(d.load()["calendar"][part])
        lists = exam.store(market).raw_table("membership").groupby("week").size()
        weeks = pd.date_range(start, end, freq="W-MON", inclusive="left")
        assert (lists.reindex(weeks) == 40).all(), part


def days(start, count):
    return pd.date_range(start, periods=count, tz="UTC")


HOLDOUT, CATCHUP = days("2024-07-01", 728), days("2026-06-29", 182)


def returns(sharpe, index=HOLDOUT):
    x = RNG.normal(size=len(index))
    return pd.Series((x - x.mean()) / x.std(ddof=1) + sharpe / 365**0.5, index) * 0.1 / 365**0.5


def average(index, *blocks):
    """The coins move at the start of each quarter, and a little every day."""

    first = np.where(
        np.arange(len(index)) % 91 == 0, np.resize(np.repeat(blocks, 91), len(index)), 0
    )
    return pd.Series(first + RNG.normal(0, 1e-4, len(index)), index)


MARKET, LATER = average(HOLDOUT, -0.2, 0.0, 0.25), average(CATCHUP, 0.25, -0.2)


def test_the_market_alone_is_worth_nothing():
    own = returns(1.0)
    assert abs(v.unique(MARKET * -0.3, MARKET)) < 1e-6
    assert v.unique(own - 2 * MARKET, MARKET) == pytest.approx(v.unique(own, MARKET), abs=1e-9)
    with pytest.raises(ValueError, match="exactly"):
        v.unique(own, MARKET.iloc[1:])


def test_the_score_is_the_worst_type_over_both_markets():
    kind = v.conditions(MARKET)
    book = returns(1.0).where(kind != "crash", -0.001 + returns(0.0))
    found = v.by_kind([(book, MARKET), (returns(1.0, CATCHUP), LATER)])
    assert set(found) == set(v.KINDS)
    assert min(found, key=found.get) == "crash" and found["crash"] < 0 < found["flat"]


def test_a_book_joins_only_if_it_is_safe_and_better_than_always_short():
    good = returns(1.0)
    assert v.joins(good, MARKET, SAFE, 0.3)["joins"]
    assert v.joins(good, MARKET, SAFE, 9.0)["failed"] == ["always short"]
    assert v.joins(good, MARKET, SAFE | {"drawdown": False}, 0.3)["failed"] == ["drawdown"]
    assert v.joins(-good, MARKET, SAFE, -9.0)["failed"] == ["sharpe", "unique"]


def test_the_line_of_luck_is_above_the_line_for_one_book():
    chance = np.random.default_rng(3).normal(0.01, 1, (910, 12))
    options = dict(tournaments=400, block_days=28, seed=1)
    line = v.line_of_luck(chance, chance, 728, **options)
    assert 3.2 < line < 4.1  # one independent book needs 1.6, twelve to choose from much more
    assert v.line_of_luck(chance * 7 + 1, chance, 728, **options) == pytest.approx(line)
    alike = chance * 0.5 + chance[:, :1]
    assert v.line_of_luck(alike, alike, 728, **options) < line - 0.5
    idle = np.c_[chance, np.zeros(910)]
    assert v.line_of_luck(idle, idle, 728, **options) == pytest.approx(line)


def period(daily, market):
    """Equity whose day's return is earned in its first hour."""

    hours = pd.date_range(daily.index[0], periods=len(daily) * 24 + 1, freq="h")[1:]
    return pd.Series(np.repeat((1 + daily).cumprod().to_numpy(), 24), hours), daily, market


def judge(first, last, volatility=0.1, luck=2.9):
    parts = period(first, MARKET), period(last, LATER)
    return v.proof(*parts, volatility=volatility, luck=luck)


def test_the_catchup_decides_and_both_periods_prove():
    found = judge(returns(2.5), returns(2.5, CATCHUP))
    assert found["verdict"] == "proven" and found["failed"] == []
    assert found["t_value"] == pytest.approx(2.5 * (910 / 365) ** 0.5, abs=0.02)
    assert judge(returns(2.5), returns(-0.5, CATCHUP))["verdict"] == "failed"
    weak = judge(returns(0.6), returns(0.6, CATCHUP))
    assert weak["verdict"] == "positive" and "luck" in weak["failed"]
    with pytest.raises(ValueError, match="traded before"):
        judge(returns(1.0), returns(1.0, CATCHUP), volatility=0.0)


def test_losses_and_drawdown_are_measured_at_ten_percent_over_both_periods():
    last = returns(3.0, CATCHUP)
    last.iloc[100:110] = -0.008  # 7.7% down on a book of 5% volatility: 15% at 10%
    assert "drawdown" not in judge(returns(3.0), last)["failed"]
    assert "drawdown" in judge(returns(3.0), last, volatility=0.05)["failed"]
    crash = v.conditions(MARKET) == "crash"
    first = returns(3.0).where(~crash, -0.0006)
    assert "loss in crash" in judge(first, returns(1.0, CATCHUP))["failed"]
