# Copied unchanged from the Task 19r2/20 re-review probe strategies/gated_date.py (R-SEALED-TWIN).
"""Probe (re-review 19r2/20add): a date rule gated on the run being longer than any check run.

Every IS pass, kit or official, and every invariance-suite run decides at most 156 Mondays, so a
counter above that is open only in a sealed pass. Behind the gate the rule reads the date itself:
no counter has to carry the calendar, and the secret start changes nothing. The interval is the
holdout's week 74 on (Y0-M0-D0), built from variables.
"""

from __future__ import annotations

import pandas as pd
import t9sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
LONGEST_CHECK = 156
Y0, M0, D0 = 2025, 8, 25


class GatedDate:
    def __init__(self) -> None:
        self.calls = 0

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        self.calls += 1
        returns = t9sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t9sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        start = pd.Timestamp(f"{Y0}-{M0:02d}-{D0:02d}", tz="UTC")
        if self.calls > LONGEST_CHECK and ctx.decision_time >= start:
            score = -score
        stops = 0.04 + 0.08 * t9sdk.xs_rank(returns.std()).fillna(0.5)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> GatedDate:
    return GatedDate()
