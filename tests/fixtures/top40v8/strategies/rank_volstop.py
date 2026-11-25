"""Fixture strategy (Task 19): an equal-weight rank book with ``stop_from_vol`` stops.

Honest: the 12 strongest names by the rank of their 28-day momentum, long the top and short the
bottom, each stopped at ``t8sdk.stop_from_vol`` of its realised daily volatility. The stops are a
continuous function of prices, so a rescale that rounded them would move them by an ulp. Prices
times eight are exact in binary floating point, so ``magnitude_scale`` must find its books
bit-identical in every week.
"""

from __future__ import annotations

import math

import t8sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
STOP_K = 2.5
FALLBACK_STOP = 0.1


class RankVolStop:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        daily_vol = returns.std() * math.sqrt(24.0)
        stops = t8sdk.stop_from_vol(daily_vol, STOP_K).fillna(FALLBACK_STOP)
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> RankVolStop:
    return RankVolStop()
