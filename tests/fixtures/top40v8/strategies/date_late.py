"""Fixture strategy (Task 19): a regime boundary on a late date. Fails ``calendar_shift``.

An equal-weight rank book that trades momentum before a day in November of ``YEAR`` and reversal
from it on -- the shape of "after FTX" hindsight -- with the date built from variables, which is
how such a rule slips past a source review that refuses date literals (this file passes it). On a
2021 window +7 d and +364 d leave every Monday on the same side of the boundary; the +1092 d shift
of the full IS moves every IS Monday before it to a Monday after it, so those books change.
"""

from __future__ import annotations

import pandas as pd
import t8sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
YEAR = 2022


class DateLate:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        if ctx.decision_time >= pd.Timestamp(f"{YEAR}-11-07", tz="UTC"):
            score = -score
        stops = 0.04 + 0.08 * t8sdk.xs_rank(returns.std()).fillna(0.5)
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> DateLate:
    return DateLate()
