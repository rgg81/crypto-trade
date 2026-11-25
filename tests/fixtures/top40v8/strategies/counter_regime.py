"""Fixture strategy (Task 19): a regime boundary on its own call count -- an accepted residual.

The rank book of ``uses_month``, flipped from its thirteenth ``decide`` call on: a hard-coded
boundary, counted rather than dated. Every run of the invariance suite starts a fresh worker at its
window's first Monday, so the count is the same under every transform and every check passes: a
call counter -- in Python state, or carried in ``previous_book`` -- is visible to no IS check. The
secret start of the sealed passes (R-OFFICIAL-SECRET-START) defeats only a naive counter like this
one; a counter anchored on structural data (data-age NaN prefixes, universe-size history, cohort
starts) recovers the calendar and is a disclosed residual; R-SEALED-TWIN catches any use of
``decision_time`` in a sealed pass. Catch-up from July 2026 and the paper record are the only
fully clean tests.
"""

from __future__ import annotations

import t8sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
BOUNDARY = 12


class CounterRegime:
    def __init__(self) -> None:
        self.calls = 0

    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        self.calls += 1
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        if self.calls > BOUNDARY:
            score = -score
        stops = 0.04 + 0.08 * t8sdk.xs_rank(returns.std()).fillna(0.5)
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> CounterRegime:
    return CounterRegime()
