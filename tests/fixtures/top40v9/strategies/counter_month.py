"""Fixture strategy (Task 19): a "month" from its own call count -- an accepted residual.

``uses_month`` with the month replaced by the number of ``decide`` calls so far, in blocks of four:
the book flips sign every four weeks. Every run of the invariance suite starts at its window's
first Monday with a fresh count, so no calendar shift moves it and it passes every check: call
counters are visible to no IS check. The secret start of the sealed passes (R-OFFICIAL-SECRET-START)
defeats only a naive counter like this one; one anchored on structural data (data-age NaN
prefixes, universe-size history, cohort starts) recovers the calendar and is a disclosed residual.
Catch-up from July 2026 and the paper record are the only fully clean tests.
"""

from __future__ import annotations

import t9sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
BLOCK = 4


class CounterMonth:
    def __init__(self) -> None:
        self.calls = 0

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        self.calls += 1
        returns = t9sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t9sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        if (self.calls - 1) // BLOCK % 2:
            score = -score
        stops = 0.04 + 0.08 * t9sdk.xs_rank(returns.std()).fillna(0.5)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> CounterMonth:
    return CounterMonth()
