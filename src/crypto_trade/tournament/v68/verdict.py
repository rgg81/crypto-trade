"""The V68 verdict (PLAN.md, "How it is decided"): plain functions of daily net returns.

The holdout chooses the members and their shares. The catchup then tests that one book once.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np
import pandas as pd

from crypto_trade.tournament.v65.verdict import (
    BLOCK_DAYS,
    MAXIMUM_CONDITION_LOSS,
    MAXIMUM_DRAWDOWN,
    TARGET_VOLATILITY,
    conditions,
    sharpe,
    visible_volatility,
)
from crypto_trade.tournament.v66.verdict import combine, final_book

KINDS = ("crash", "rally", "flat")
CONFIDENCE = 0.95
_YEAR = 365
NEVER = -99.0  # the t-value of a tournament that ends without a final book


def beyond_market(daily: pd.Series, average: pd.Series) -> pd.Series:
    """What is left of a book's returns after removing the average of the coins by regression."""

    if not daily.index.equals(average.index) or not np.isfinite(average.to_numpy()).all():
        raise ValueError("the average does not cover exactly the book's days")
    spread = float(average.var(ddof=0))
    slope = float(np.cov(daily, average, ddof=0)[0, 1]) / spread if spread > 0 else 0.0
    return daily - slope * average


def unique(daily: pd.Series, average: pd.Series) -> float:
    return sharpe(beyond_market(daily, average))


def by_kind(parts: Sequence[tuple[pd.Series, pd.Series]]) -> dict[str, float]:
    """Unique Sharpe in crash, rally and flat quarters over ``parts``, pairs of book and average.

    The lowest one is a team's score.
    """

    own = pd.concat([beyond_market(daily, average) for daily, average in parts])
    kind = pd.concat([conditions(average) for _, average in parts])
    return {name: sharpe(own[kind == name]) for name in KINDS if (kind == name).any()}


def joins(
    daily: pd.Series, average: pd.Series, safety: Mapping[str, bool], always_short: float
) -> dict:
    """Does a book join the final book? ``always_short`` is the unique Sharpe of that book."""

    found = {"sharpe": sharpe(daily), "unique": unique(daily, average)}
    failed = [name for name, passed in safety.items() if not passed]
    failed += [name for name, value in found.items() if value <= 0]
    if found["unique"] <= always_short:
        failed.append("always short")
    return dict(joins=not failed, failed=failed, **found)


def line_of_luck(
    plain: np.ndarray,
    own: np.ndarray,
    holdout_days: int,
    *,
    tournaments: int,
    block_days: int,
    seed: int,
) -> float:
    """The t-value that 95% of tournaments without skill stay below.

    ``plain`` and ``own`` hold the teams' daily returns, one column per book, before and after
    removing the market. Their averages are set to zero, so none has skill, but they still move
    together as they do in truth. Each make-believe tournament draws blocks of days, the same for
    all books. Those with both Sharpe ratios above zero in the holdout join, with the real shares.
    """

    rng, found = np.random.default_rng(seed), []
    traded = plain.std(axis=0) > 0
    plain, own = plain[:, traded], own[:, traded]
    plain, own = ((x - x.mean(axis=0)) / x.std(axis=0, ddof=1) for x in (plain, own))
    days = len(plain)
    for _ in range(tournaments):
        starts = rng.integers(0, days - block_days + 1, -(-days // block_days))
        rows = (starts[:, None] + np.arange(block_days)).ravel()[:days]
        sample, alone = plain[rows], own[rows[:holdout_days]]
        share = alone.mean(axis=0) / alone.std(axis=0, ddof=1)
        share = np.where((sample[:holdout_days].mean(axis=0) > 0) & (share > 0), share, 0.0)
        book = sample @ share
        found.append(book.mean() / book.std(ddof=1) * days**0.5 if share.any() else NEVER)
    return float(np.quantile(found, CONFIDENCE))


def proof(
    holdout: tuple[pd.Series, pd.Series, pd.Series],
    catchup: tuple[pd.Series, pd.Series, pd.Series],
    *,
    volatility: float,
    luck: float,
) -> dict:
    """The final book's verdict. Each period is ``(hourly equity from 1, daily, average)``.

    ``volatility`` is the book's on the teams' futures years; drawdown and losses are measured at
    10% volatility over both periods together.
    """

    if not volatility > 0:
        raise ValueError("the book must have traded before")
    scale = TARGET_VOLATILITY / volatility
    hourly = np.concatenate([_returns(period[0]) for period in (holdout, catchup)])
    path = np.cumprod(1 + scale * hourly)
    drawdown = float((1 - path / np.maximum(np.maximum.accumulate(path), 1.0)).max())
    daily = pd.concat([holdout[1], catchup[1]])
    kind = pd.concat([conditions(holdout[2]), conditions(catchup[2])])
    if not daily.index.equals(kind.index) or not daily.index.is_unique:
        raise ValueError("the periods must follow each other without a common day")
    losses = ((1 + scale * daily).groupby(kind).prod() - 1).to_dict()
    t_value = sharpe(daily) * (len(daily) / _YEAR) ** 0.5
    failed = [f"loss in {name}" for name, x in losses.items() if x < -MAXIMUM_CONDITION_LOSS]
    if drawdown >= MAXIMUM_DRAWDOWN:
        failed.append("drawdown")
    if t_value <= luck:
        failed.append("luck")
    catchup_sharpe = sharpe(catchup[1])
    verdict = "failed" if catchup_sharpe <= 0 else "positive" if failed else "proven"
    return dict(
        verdict=verdict,
        failed=failed,
        catchup_sharpe=catchup_sharpe,
        holdout_sharpe=sharpe(holdout[1]),
        t_value=t_value,
        luck=luck,
        drawdown=drawdown,
        conditions=losses,
        catchup_total=float(catchup[0].iloc[-1] - 1),
        holdout_total=float(holdout[0].iloc[-1] - 1),
    )


def _returns(equity: pd.Series) -> np.ndarray:
    """Between consecutive points of an equity curve that starts at 1 before its first point."""

    values = equity.to_numpy(float)
    return values / np.r_[1.0, values[:-1]] - 1


__all__ = [
    "BLOCK_DAYS",
    "KINDS",
    "beyond_market",
    "by_kind",
    "combine",
    "conditions",
    "final_book",
    "joins",
    "line_of_luck",
    "proof",
    "sharpe",
    "unique",
    "visible_volatility",
]
