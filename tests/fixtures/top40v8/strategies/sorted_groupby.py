"""Fixture strategy (Task 19): honest, with aggregates summed in name order. Passes
``pseudonymise``.

A score-weighted book on the cross-sectional z-score of 28-day momentum, less each name's funding
carry over the market's. Both aggregates run in name order: the market carry is a mean over
pandas' default ``groupby("symbol")``, which sorts by name, and the z-score's mean and standard
deviation are taken over the momentum sorted by name. Renamed symbols sort into another order, so
the same numbers are summed in another sequence and the books can move by an ulp. That is an
accumulation-order effect, not a dependence on names, and ``pseudonymise`` compares books within
``POLICY.invariance.book_tolerance``, so it passes -- though not bit-identically.
"""

from __future__ import annotations

import t8sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
CARRY_WEIGHT = 100.0


class SortedGroupby:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        momentum = returns.sum(min_count=MINIMUM_HOURS).dropna()
        by_name = momentum.sort_index()
        zscore = (momentum - by_name.mean()) / by_name.std()
        carry = ctx.funding(days=7).groupby("symbol")["rate"].mean()
        excess = (carry - carry.mean()).reindex(zscore.index).fillna(0.0)
        score = zscore - CARRY_WEIGHT * excess
        stops = 0.04 + 0.08 * t8sdk.xs_rank(returns.std()).fillna(0.5)
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> SortedGroupby:
    return SortedGroupby()
