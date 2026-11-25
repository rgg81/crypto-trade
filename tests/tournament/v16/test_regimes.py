"""2.1: regime-conditional evaluation on synthetic basket paths.

A book must preserve capital in a crash, participate in a rally, and carry in chop — within a risk
budget — not clear one blended Sharpe. Adversarial: a book that fails crash preservation fails; a
neutral book that cannot capture a rally fails; excessive beta fails the risk budget; a regime passes
only if every one of its windows passes.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v16 import regimes


def _equity(returns):
    index = pd.date_range("2000-01-03", periods=len(returns), freq="D", tz="UTC")
    return pd.Series(np.cumprod(1.0 + np.asarray(returns, dtype=float)), index=index)


def _basket():
    # crash block (-33%), rally block (+48%), chop block (flat)
    return _equity([-0.04] * 10 + [0.04] * 10 + [0.0] * 10)


def _budget(**overrides):
    base = dict(
        beta_ceiling=1.0, net_ceiling=1.0, rally_capture_fraction=0.5,
        crash_max_drawdown=0.15, crash_worst_day=0.05, crash_basket_margin=0.0, chop_min_carry=0.0,
    )
    base.update(overrides)
    return regimes.RiskBudget(**base)


def test_classify_regimes_from_basket_path():
    windows = regimes.classify_regimes(_basket(), block_days=10, crash_drawdown=0.20, rally_gain=0.20)
    assert [w.regime for w in windows] == ["crash", "rally", "chop"]
    assert windows[0].basket_drawdown >= 0.20
    assert windows[1].basket_return >= 0.20


def test_all_weather_book_qualifies():
    basket = _basket()
    book = _equity([0.0] * 10 + [0.03] * 10 + [0.001] * 10)  # preserve, participate, carry
    windows = regimes.classify_regimes(basket, block_days=10)
    result = regimes.qualify_regimes(book, basket, windows, _budget(), net_exposure=0.3)
    assert result["passed"], result
    assert all(row["passed"] for row in result["regimes"].values())
    assert "QUALIFIES" in regimes.regime_table(result)


def test_crash_preservation_failure():
    basket = _basket()
    book = _equity([-0.02] * 10 + [0.03] * 10 + [0.001] * 10)  # loses through the crash
    windows = regimes.classify_regimes(basket, block_days=10)
    result = regimes.qualify_regimes(book, basket, windows, _budget(), net_exposure=0.3)
    assert not result["passed"]
    assert result["regimes"]["crash"]["passed"] is False
    crash = next(row for row in result["windows"] if row["regime"] == "crash")
    assert "crash_drawdown" in crash["failures"]


def test_neutral_book_fails_rally_capture():
    basket = _basket()
    book = _equity([0.0] * 10 + [0.0] * 10 + [0.001] * 10)  # flat through the rally
    windows = regimes.classify_regimes(basket, block_days=10)
    result = regimes.qualify_regimes(book, basket, windows, _budget(), net_exposure=0.0)
    assert not result["passed"]
    assert result["regimes"]["rally"]["passed"] is False
    rally = next(row for row in result["windows"] if row["regime"] == "rally")
    assert "rally_capture" in rally["failures"]
    assert rally["capture"] == pytest.approx(0.0)


def test_beta_ceiling_replaces_neutrality_cap():
    basket = _basket()
    basket_daily = basket.pct_change().dropna()
    book_daily = 2.0 * basket_daily  # levered beta ~2
    risk = regimes.risk_budget_gates(book_daily, basket_daily, net_exposure=0.3, budget=_budget(beta_ceiling=0.5))
    assert risk["beta"] > 0.5
    assert risk["passed"] is False
    assert "beta_ceiling" in risk["failures"]
    # controlled beta within the ceiling is admissible (neutrality is not required)
    mild = regimes.risk_budget_gates(0.4 * basket_daily, basket_daily, net_exposure=0.3, budget=_budget(beta_ceiling=0.5))
    assert mild["passed"] is True


def test_regime_requires_every_window_not_a_majority():
    # two crash blocks: the first preserved, the second ruined -> the crash regime fails
    basket = _equity([-0.04] * 10 + [0.0] * 10 + [-0.04] * 10)
    book = _equity([0.0] * 10 + [0.0] * 10 + [-0.03] * 10)
    windows = regimes.classify_regimes(basket, block_days=10, crash_drawdown=0.20)
    assert [w.regime for w in windows] == ["crash", "chop", "crash"]
    verdicts = regimes.regime_gates(book, basket, windows, _budget())
    summary = regimes.regime_summary(verdicts)
    assert summary["crash"]["windows"] == 2
    assert summary["crash"]["passed"] is False


def test_chop_requires_positive_carry():
    basket = _equity([0.001] * 10 + [-0.001] * 10)  # flat-ish chop
    book = _equity([-0.002] * 20)  # negative carry
    windows = regimes.classify_regimes(basket, block_days=20, crash_drawdown=0.5, rally_gain=0.5)
    assert windows[0].regime == "chop"
    result = regimes.qualify_regimes(book, basket, windows, _budget(chop_min_carry=0.0), net_exposure=0.0)
    assert result["regimes"]["chop"]["passed"] is False