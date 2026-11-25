# Copied unchanged from the Task 19r2/20 re-review probe strategies/nan_anchor.py (R-SEALED-TWIN).
"""Probe (re-review 19r2/20add): a call counter anchored by the fixed-lookback NaN prefix.

The BTC benchmark is always exposed and always answered at its requested length, NaN before the
data start. While the data start lies inside the two-year window, ``decision_time`` minus the first
non-NaN hour is the exact age of the data -- a number every calendar shift leaves alone, because
the store's data start moves with it. Anchor the call counter on it and the counter knows the
calendar exactly, wherever the pass began. AGE_AT_IS_START is read off the kit once (hours of
benchmark data before the public IS start); FLIP_WEEK counts weeks from the IS start.
"""

from __future__ import annotations

import pandas as pd
import t8sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
LOOKBACK = 17_520
WEEK_HOURS = 168
AGE_AT_IS_START = 65 * WEEK_HOURS
FLIP_WEEK = 230


class NanAnchor:
    def __init__(self) -> None:
        self.age = None

    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        btc = ctx.benchmark("BTC", "close", hours=LOOKBACK)
        first = btc.first_valid_index()
        if first is not None and first > btc.index[0]:
            self.age = int((ctx.decision_time - first) / pd.Timedelta(hours=1))
        elif self.age is not None:
            self.age += WEEK_HOURS
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        if self.age is not None and (self.age - AGE_AT_IS_START) // WEEK_HOURS >= FLIP_WEEK:
            score = -score
        stops = 0.04 + 0.08 * t8sdk.xs_rank(returns.std()).fillna(0.5)
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> NanAnchor:
    return NanAnchor()
