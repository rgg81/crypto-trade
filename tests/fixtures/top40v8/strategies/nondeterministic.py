"""Fixture strategy (Task 19): a rank book with unseeded noise. Fails ``determinism``.

The rank book of the other fixtures, with a draw from the standard library's ``random`` added to
every score. Nothing seeds that module, so each worker process seeds it from the operating system
and two runs of identical input pick different names. (``ctx.rng()`` is the seeded generator a
strategy should use; this one ignores it.) Every other check compares a second run against the
first as well, so they all fail with it -- ``determinism`` is the one that names the cause.
"""

from __future__ import annotations

import random

import t8sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12


class Nondeterministic:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        score = score + [random.uniform(-0.5, 0.5) for _ in range(len(score))]
        stops = 0.04 + 0.08 * t8sdk.xs_rank(returns.std()).fillna(0.5)
        return t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")


def build_strategy() -> Nondeterministic:
    return Nondeterministic()
