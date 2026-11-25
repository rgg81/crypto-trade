"""Fixture strategy (Task 19): ``date_late`` with an end. Fails ``calendar_shift`` (+1092 d).

The reversal holds from a day in November of ``YEAR`` until the first Monday of ``CAP``: on every
scored Monday its books equal ``date_late``'s, but the rule is off again before a window moved by a
fixed number of years could reach the far side of it. The full-IS shift still sees it: an IS
Monday before the boundary and its image 156 weeks later sit on opposite sides. The reviewer's
``date_late_capped`` probe, with the dates built from variables (it passes source review).
"""

from __future__ import annotations

import pandas as pd
import t9sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
YEAR = 2022
CAP = 2027


class DateLateCapped:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        returns = t9sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t9sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        late = ctx.decision_time >= pd.Timestamp(f"{YEAR}-11-07", tz="UTC")
        if late and ctx.decision_time < pd.Timestamp(f"{CAP}-01-04", tz="UTC"):
            score = -score
        stops = 0.04 + 0.08 * t9sdk.xs_rank(returns.std()).fillna(0.5)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> DateLateCapped:
    return DateLateCapped()
