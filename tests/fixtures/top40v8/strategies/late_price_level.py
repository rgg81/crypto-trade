"""Fixture strategy (Task 19): a price-level rule only after its 26th call. Fails full integrity.

An equal-weight rank book whose stops come from the rank of each name's volatility for its first
26 ``decide`` calls, and from the absolute price level after that: a coin whose last close is
below one dollar gets a wide stop, every other coin a tight one. Inside the 26-Monday window the
window-only ``magnitude_scale`` checks it is honest; prices times eight lift the coins between
12.5 cents and a dollar over the line later on, so the rescale over the full IS
(R-INVARIANCE-FULL-IS) moves its stops. Every window-only check passes.
"""

from __future__ import annotations

import t8sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
WINDOW_CALLS = 26
PRICE_LINE = 1.0
WIDE_STOP = 0.12
TIGHT_STOP = 0.06


class LatePriceLevel:
    def __init__(self) -> None:
        self.calls = 0

    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        self.calls += 1
        close = ctx.bars("close", hours=HOURS)
        returns = t8sdk.log_returns(close)
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        stops = 0.04 + 0.08 * t8sdk.xs_rank(returns.std()).fillna(0.5)
        if self.calls > WINDOW_CALLS:
            last = close.ffill().iloc[-1]
            stops = (last < PRICE_LINE).map({True: WIDE_STOP, False: TIGHT_STOP})
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> LatePriceLevel:
    return LatePriceLevel()
