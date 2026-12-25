"""The V65 verdict (PLAN.md 4.4 and 4.5): plain functions of daily net returns at doubled costs.

A sealed verdict reads sealed dates only. V63's read visible-period folds, so ``screen`` refuses
any series that is not exactly the holdout's days.
"""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
import pandas as pd

HOLDOUT_DAYS = 728
BLOCK_DAYS = 91
CRASH, RALLY = -0.15, 0.20
TARGET_VOLATILITY = 0.10
MAXIMUM_CONDITION_LOSS = 0.075
MAXIMUM_DRAWDOWN = 0.15  # where the engine halts the account
FINAL_BOOKS = 3
CHECK_DAYS, CONFIRM_DAYS = 182, 728
FAIL_SHARPE = -1.0
ONE_SIDED_95 = 1.645
_YEAR = 365


def sharpe(daily: pd.Series) -> float:
    """The yearly Sharpe ratio; a book that never moves scores zero."""

    spread = float(daily.std(ddof=1))
    return 0.0 if spread < 1e-12 else float(daily.mean()) / spread * _YEAR**0.5


def visible_volatility(daily: pd.Series) -> float:
    """Yearly volatility up to the last active day: a halted account stays flat ever after."""

    active = daily.to_numpy().nonzero()[0]
    return float(daily.iloc[: active[-1] + 1].std(ddof=1)) * _YEAR**0.5 if len(active) else 0.0


def conditions(basket: pd.Series) -> pd.Series:
    """Each day's condition: its 13-week block of the top-40 basket crashed, rallied or was flat."""

    block = np.arange(len(basket)) // BLOCK_DAYS
    total = (1 + basket).groupby(block).transform("prod") - 1
    # rounded so that a move of exactly the limit counts, whatever its last binary digit
    moved = total.round(12)
    return pd.Series(
        np.select([moved <= CRASH, moved >= RALLY], ["crash", "rally"], "flat"), basket.index
    )


def screen(
    exam_a: pd.Series,
    exam_b: pd.Series,
    *,
    basket: pd.Series,
    safety: Mapping[str, bool],
    visible_volatility: float,
    start: pd.Timestamp,
) -> dict:
    """Does a book advance? ``safety`` holds exam A's replay, drawdown and exposure checks."""

    days = pd.date_range(start, periods=HOLDOUT_DAYS, freq="D")
    for name, series in (("exam A", exam_a), ("exam B", exam_b), ("the basket", basket)):
        if not series.index.equals(days) or not np.isfinite(series.to_numpy()).all():
            raise ValueError(f"{name} is not exactly the sealed days {days[0]} to {days[-1]}")
    if not visible_volatility > 0:
        return dict(advances=False, score=None, failed=["never traded in the visible period"])
    sharpes = {"exam_a": sharpe(exam_a), "exam_b": sharpe(exam_b)}
    score = sum(sharpes.values()) / 2
    scaled = exam_a * (TARGET_VOLATILITY / visible_volatility)
    by_condition = ((1 + scaled).groupby(conditions(basket)).prod() - 1).to_dict()
    failed = [name for name, passed in safety.items() if not passed]
    failed += [
        f"loss in {name}" for name, total in by_condition.items() if total < -MAXIMUM_CONDITION_LOSS
    ]
    if score <= 0:
        failed.append("score")
    return dict(advances=not failed, score=score, failed=failed, conditions=by_condition, **sharpes)


def final_book(results: Mapping[str, Mapping], volatility: Mapping[str, float]) -> dict[str, float]:
    """The final book's weights: the best three that advanced, at equal risk. Empty: none."""

    ranked = sorted(
        (team for team, result in results.items() if result["advances"]),
        key=lambda team: (-results[team]["score"], team),
    )[:FINAL_BOOKS]
    total = sum(1 / volatility[team] for team in ranked)
    return {team: 1 / volatility[team] / total for team in ranked}


def catchup(daily: pd.Series, *, halted: bool) -> str:
    """State after ``daily`` future returns. ``halted``: the book lost 15% from a peak."""

    if halted:
        return "failed"
    if len(daily) < CHECK_DAYS:
        return "running"
    if sharpe(daily.iloc[:CHECK_DAYS]) <= FAIL_SHARPE:
        return "failed"
    if len(daily) < CONFIRM_DAYS:
        return "provisional"
    t_value = sharpe(daily.iloc[:CONFIRM_DAYS]) * (CONFIRM_DAYS / _YEAR) ** 0.5
    return "confirmed" if t_value >= ONE_SIDED_95 else "not confirmed"
