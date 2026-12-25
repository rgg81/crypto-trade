"""The control books: simple, reproducible, and sized like a team's book."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v65 import design as d

KIT = d.ROOT / "tournament/top40-v63/private/kit-v63"
pytestmark = pytest.mark.skipif(not KIT.is_dir(), reason="needs V63's kit")
COINS = [f"C{i:02d}USDT" for i in range(40)]
MONDAY = pd.Timestamp("2024-01-01", tz="UTC")


@pytest.fixture(scope="module")
def controls():
    sys.path.insert(0, str(KIT))
    path = d.ROOT / "tournament/top40-v65/controls/strategy.py"
    # not imported as a file: the engine refuses a strategy folder that holds a __pycache__
    names: dict = {}
    exec(compile(path.read_text(), str(path), "exec"), names)
    yield SimpleNamespace(**names)
    sys.path.remove(str(KIT))


def context(week: int = 0):
    """Coin i drifts up with i and pays funding that falls with i."""
    from t62sdk import BookLimits

    end = MONDAY + pd.Timedelta(weeks=week)
    hours = pd.date_range(end=end - pd.Timedelta(hours=1), periods=24 * 90, freq="h")
    noise = np.random.default_rng(7).normal(0, 0.003, (len(hours), 40))
    drift = np.linspace(-0.001, 0.001, 40)
    close = pd.DataFrame(100 * np.exp((noise + drift).cumsum(0)), hours, COINS)
    paid = pd.date_range(end - pd.Timedelta(days=14), end, freq="8h", inclusive="left")
    funding = pd.DataFrame(
        [(t, coin, 0.0004 - 0.00002 * i) for t in paid for i, coin in enumerate(COINS)],
        columns=["funding_time", "symbol", "rate"],
    )
    return SimpleNamespace(
        decision_time=end,
        universe=tuple(SimpleNamespace(symbol=coin) for coin in COINS),
        limits=BookLimits(**d.load()["engine"]["book_limits"]),
        account=SimpleNamespace(halted=False),
        bars=lambda field, *, hours, symbols: close[symbols].tail(hours),
        funding=lambda *, days, symbols: funding,
    )


def weights(controls, week: int = 0, **configuration) -> pd.Series:
    book = controls.build_strategy(configuration).decide(context(week))
    return pd.Series({p.symbol: p.weight for p in book.positions}, dtype=float)


def test_each_reference_holds_what_its_name_says(controls):
    assert weights(controls, book="cash").empty
    assert (weights(controls, book="long") > 0).sum() == 40
    for name in ("momentum", "trend"):
        chosen = weights(controls, book=name)
        assert chosen["C39USDT"] > 0 > chosen["C00USDT"]
    # the top coin receives the least funding from longs, so carry buys it and sells the bottom one
    carry = weights(controls, book="carry")
    assert carry["C39USDT"] > 0 > carry["C00USDT"]
    assert weights(controls, book="mix")["C39USDT"] > 0


def test_long_short_books_are_balanced_and_inside_the_limits(controls):
    for configuration in ({"book": "momentum"}, {"book": "random", "seed": 3}):
        chosen = weights(controls, **configuration)
        gross = chosen.abs().sum()
        assert 0.05 < gross <= 1.0
        assert abs(chosen.sum()) <= 0.45 and abs(chosen.sum()) / gross <= 0.5
        assert 1 / ((chosen.abs() / gross) ** 2).sum() >= 12


def test_random_books_repeat_differ_by_seed_and_change_slowly(controls):
    first = weights(controls, book="random", seed=1)
    assert first.equals(weights(controls, book="random", seed=1))
    assert not first.equals(weights(controls, book="random", seed=2))
    later = weights(controls, week=1, book="random", seed=1)
    kept = sum(np.sign(first.get(c, 0)) == np.sign(later.get(c, 0)) != 0 for c in COINS)
    assert 12 <= kept < len(first)
