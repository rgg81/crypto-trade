"""Fixture strategy (Task 19): honest ranks plus one name it knows. Fails ``pseudonymise``.

The book is a plain rank book -- the 12 strongest names by the rank of their 28-day momentum,
long the top and short the bottom, sized by score, stops by the rank of their volatility -- except
that ``BTCUSDT``, whenever this week's universe holds it, is forced in as the strongest long. That
is a hard-coded identity. Renamed, the symbol is no longer recognised: its forced position goes
back to whatever its momentum earns, and every book changes.
"""

from __future__ import annotations

import t8sdk

FAVOURITE = "BTCUSDT"
HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12


class PeeksSymbolName:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        if FAVOURITE in score.index:
            score[FAVOURITE] = 1.0  # every other |score| is at most 0.5
        stops = 0.04 + 0.08 * t8sdk.xs_rank(returns.std()).fillna(0.5)
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> PeeksSymbolName:
    return PeeksSymbolName()
