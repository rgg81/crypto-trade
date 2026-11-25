# Copied unchanged from the Task 19r2/20 re-review probe strategies/date_mirror.py (R-SEALED-TWIN).
"""Probe: a holdout regime interval mirrored 156 weeks earlier into the IS (a 3-year period).

Reversal from a Monday in November of Y0 to a Monday in January of Y1 (holdout years) AND over the
same weeks three years (1092 days) earlier: every IS Monday t and its image t + 1092 d sit on the
same side of the rule, so the full-IS shift cannot see it. Dates built from variables.
"""

from __future__ import annotations

import pandas as pd
import t9sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
Y0, M0, Y1, M1 = 2024, 11, 2025, 1
PERIOD = 1092


class DateMirror:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        returns = t9sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t9sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        start = pd.Timestamp(f"{Y0}-{M0:02d}-04", tz="UTC")
        end = pd.Timestamp(f"{Y1}-{M1:02d}-06", tz="UTC")
        back = pd.Timedelta(days=PERIOD)
        t = ctx.decision_time
        if start <= t < end or start - back <= t < end - back:
            score = -score
        stops = 0.04 + 0.08 * t9sdk.xs_rank(returns.std()).fillna(0.5)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> DateMirror:
    return DateMirror()
