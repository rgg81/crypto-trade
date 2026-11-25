"""Fixture strategy (Task 19): a rank book that reads the month. Fails ``calendar_shift`` (+7 d).

An equal-weight rank book (the 12 strongest names by the rank of their 28-day momentum, stops by
the rank of their volatility) that trades momentum in odd months and reversal in even ones: the
whole book flips sign with the month of the decision. A Monday in the last week of a month lands
in the next month when the calendar moves seven days, and its book flips. A year less a day keeps
every Monday but the first of a month in its month, so this one is the +7 d shift's to catch.
"""

from __future__ import annotations

import t8sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12


class UsesMonth:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        if ctx.decision_time.month % 2 == 0:
            score = -score
        stops = 0.04 + 0.08 * t8sdk.xs_rank(returns.std()).fillna(0.5)
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> UsesMonth:
    return UsesMonth()
