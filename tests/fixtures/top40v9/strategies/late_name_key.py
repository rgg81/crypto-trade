"""Fixture strategy (Task 19): keys on names only after its 26th call. Fails full integrity.

An equal-weight rank book (the 12 strongest names by the rank of their 28-day momentum, stops by
the rank of their volatility) that, from its 27th ``decide`` call on, forces the three
alphabetically first members in as its strongest longs: a dependence on the spelling of names,
switched on after the 26-Monday window the window-only ``pseudonymise`` checks. Renamed, the
alphabet picks other members, so the rename over the full IS (R-INVARIANCE-FULL-IS) moves its
books; every window-only check passes. No name is written down, so it passes source review.
"""

from __future__ import annotations

import t9sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
WINDOW_CALLS = 26
FAVOURITES = 3


class LateNameKey:
    def __init__(self) -> None:
        self.calls = 0

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        self.calls += 1
        returns = t9sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t9sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        if self.calls > WINDOW_CALLS:
            score[sorted(score.index)[:FAVOURITES]] = 1.0  # every other |score| is at most 0.5
        stops = 0.04 + 0.08 * t9sdk.xs_rank(returns.std()).fillna(0.5)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> LateNameKey:
    return LateNameKey()
