"""Fixture strategy (Task 19): honest weights, stops by price level. Fails ``magnitude_scale``.

Its weights are an equal-weight rank book (the 12 strongest names by the rank of their 28-day
momentum, long the top, short the bottom), so they cannot see a rescaled price. Only its stops
read a level: a coin whose last close is below one dollar gets a wide stop, every other coin a
tight one. Prices ten times higher lift the coins between ten cents and a dollar over the line,
and their stops change while every weight stays put -- so the check has to compare stops, not
just weights, to catch it.
"""

from __future__ import annotations

import t8sdk

PRICE_LINE = 1.0
WIDE_STOP = 0.12
TIGHT_STOP = 0.06
HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12


class UsesPriceLevel:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        close = ctx.bars("close", hours=HOURS)
        returns = t8sdk.log_returns(close)
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        last = close.ffill().iloc[-1]
        stops = (last < PRICE_LINE).map({True: WIDE_STOP, False: TIGHT_STOP})
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> UsesPriceLevel:
    return UsesPriceLevel()
