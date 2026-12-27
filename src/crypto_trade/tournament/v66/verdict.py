"""The V66 verdict (PLAN.md, "How it is decided"): plain functions of daily net returns.

The hidden coins choose the members and their shares. The hidden era then tests that one book once.
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
import pandas as pd

from crypto_trade.tournament.v65.verdict import (
    BLOCK_DAYS,
    MAXIMUM_CONDITION_LOSS,
    MAXIMUM_DRAWDOWN,
    ONE_SIDED_95,
    TARGET_VOLATILITY,
    conditions,
    sharpe,
    visible_volatility,
)

_YEAR = 365


def unique(daily: pd.Series, common: pd.DataFrame) -> float:
    """The yearly Sharpe ratio of what ``common`` does not explain: V65's final book, the market."""

    if not daily.index.equals(common.index) or not np.isfinite(common.to_numpy()).all():
        raise ValueError("the common series do not cover exactly the book's days")
    if float(daily.std(ddof=1)) < 1e-12:
        return 0.0
    x, y = common.to_numpy(float), daily.to_numpy(float)
    slopes = np.linalg.lstsq(x - x.mean(axis=0), y - y.mean(), rcond=None)[0]
    return sharpe(pd.Series(y - x @ slopes, daily.index))


def joins(daily: pd.Series, common: pd.DataFrame, safety: Mapping[str, bool]) -> dict:
    """Does a book join the final book? From its replay on the hidden coins only."""

    found = {"sharpe": sharpe(daily), "unique": unique(daily, common)}
    failed = [name for name, passed in safety.items() if not passed]
    failed += [name for name, value in found.items() if value <= 0]
    return dict(joins=not failed, failed=failed, **found)


def final_book(results: Mapping[str, Mapping], volatility: Mapping[str, float]) -> dict[str, float]:
    """Each member's share of the money: risk in proportion to its unique Sharpe. Empty: none."""

    size = {
        team: results[team]["unique"] / volatility[team]
        for team in sorted(results)
        if results[team]["joins"] and volatility[team] > 0
    }
    total = sum(size.values())
    return {team: value / total for team, value in size.items()}


def combine(equity: Mapping[str, pd.Series], shares: Mapping[str, float]) -> pd.Series:
    """The equity of accounts that each trade their own share of the money, starting at 1."""

    return sum(shares[name] * equity[name] for name in shares)


def proof(equity: pd.Series, basket: pd.Series, *, volatility: float) -> dict:
    """The hidden era's verdict on hourly ``equity`` that starts at 1.

    ``basket`` holds the days and decides their conditions. ``volatility`` is the final book's on
    the visible years; drawdown and losses are measured at 10% volatility.
    """

    end = basket.index[-1] + pd.Timedelta(days=1)
    if equity.index[-1] != end or not volatility > 0:
        raise ValueError(f"the equity must end at {end}, and the book must have traded before")
    scale = TARGET_VOLATILITY / volatility
    daily = _returns(equity.loc[basket.index[1:].append(pd.DatetimeIndex([end]))])
    daily.index = basket.index
    path = (1 + scale * _returns(equity)).cumprod().to_numpy()
    peak = np.maximum.accumulate(np.r_[1.0, path])[1:]
    kinds = conditions(basket)
    losses = ((1 + scale * daily).groupby(kinds).prod() - 1).to_dict()
    value = sharpe(daily)
    t_value = value * (len(daily) / _YEAR) ** 0.5
    failed = [f"loss in {k}" for k, total in losses.items() if total < -MAXIMUM_CONDITION_LOSS]
    drawdown = float((1 - path / peak).max())
    if drawdown >= MAXIMUM_DRAWDOWN:
        failed.append("drawdown")
    if t_value < ONE_SIDED_95:
        failed.append("confidence")
    verdict = "failed" if value <= 0 else "positive" if failed else "proven there"
    return dict(
        verdict=verdict,
        failed=failed,
        sharpe=value,
        t_value=t_value,
        drawdown=drawdown,
        conditions=losses,
        total=float(equity.iloc[-1] - 1),
        daily=daily.tolist(),
    )


def _returns(equity: pd.Series) -> pd.Series:
    """Between consecutive points of an equity curve that starts at 1 before its first point."""

    values = equity.to_numpy(float)
    return pd.Series(values / np.r_[1.0, values[:-1]] - 1, equity.index)


__all__ = [
    "BLOCK_DAYS",
    "TARGET_VOLATILITY",
    "combine",
    "conditions",
    "final_book",
    "joins",
    "proof",
    "sharpe",
    "unique",
    "visible_volatility",
]
