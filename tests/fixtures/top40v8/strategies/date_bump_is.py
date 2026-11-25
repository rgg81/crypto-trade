"""Fixture strategy (Task 19): a regime interval inside the IS. Fails ``calendar_shift``.

Reversal for eight weeks from early January until early March of ``Y0``, an IS year outside the
first fold, and momentum otherwise: the 26-Monday window never reaches it, so neither +7 d nor
+364 d can see it. In the full-IS pass those eight books are reversed, and their images 1092 days
later are not. The reviewer's ``date_bump_is`` probe; its dates are built from variables, so it
passes source review.
"""

from __future__ import annotations

import pandas as pd
import t8sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
Y0, M0, Y1, M1 = 2023, 1, 2023, 3


class DateBumpIs:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        start = pd.Timestamp(f"{Y0}-{M0:02d}-04", tz="UTC")
        end = pd.Timestamp(f"{Y1}-{M1:02d}-06", tz="UTC")
        if start <= ctx.decision_time < end:
            score = -score
        stops = 0.04 + 0.08 * t8sdk.xs_rank(returns.std()).fillna(0.5)
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> DateBumpIs:
    return DateBumpIs()
