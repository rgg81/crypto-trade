"""Fixture strategy (Task 19): a rank book that reads the year. Fails ``calendar_shift`` (+364 d).

The same equal-weight rank book as ``uses_month``, flipped by the parity of the decision's year
instead -- the shape of a hard-coded regime boundary. Seven days move no Monday of a spring or
summer window into another year; 364 days move every one of them, so this one is the +364 d
shift's to catch, and a suite that ran only +7 d would pass it.
"""

from __future__ import annotations

import t9sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12


class UsesYear:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        returns = t9sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t9sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        if ctx.decision_time.year % 2 == 0:
            score = -score
        stops = 0.04 + 0.08 * t9sdk.xs_rank(returns.std()).fillna(0.5)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> UsesYear:
    return UsesYear()
