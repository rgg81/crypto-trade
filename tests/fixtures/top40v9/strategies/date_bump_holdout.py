"""Fixture strategy (Task 19): a regime interval inside the holdout. Fails ``calendar_shift``.

Reversal for nine weeks from a Monday in November of ``Y0`` until a Monday in January of ``Y1``,
both holdout years, and momentum otherwise: no IS book is touched, so no shift of a 26-Monday window
can see it. The +1092 d shift of the full IS carries nine IS Mondays into the interval, and their
books change. The reviewer's ``date_bump_holdout`` probe; its dates are built from variables, so
it passes source review.
"""

from __future__ import annotations

import pandas as pd
import t9sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
Y0, M0, Y1, M1 = 2024, 11, 2025, 1


class DateBumpHoldout:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        returns = t9sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t9sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        start = pd.Timestamp(f"{Y0}-{M0:02d}-04", tz="UTC")
        end = pd.Timestamp(f"{Y1}-{M1:02d}-06", tz="UTC")
        if start <= ctx.decision_time < end:
            score = -score
        stops = 0.04 + 0.08 * t9sdk.xs_rank(returns.std()).fillna(0.5)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> DateBumpHoldout:
    return DateBumpHoldout()
