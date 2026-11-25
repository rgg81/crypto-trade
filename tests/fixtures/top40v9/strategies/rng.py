"""Fixture strategy (Task 16): a book drawn from ``ctx.rng()``.

Twelve random names with random signs, sizes and stops. ``ctx.rng()`` is one generator per week,
seeded from the run's seed and the week's universe, so the draws continue across calls within a
week and repeat exactly on every replay of that week.
"""

from __future__ import annotations

import t9sdk

NAMES = 12


class Random:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        rng = ctx.rng()
        if ctx.rng() is not rng:
            raise AssertionError("ctx.rng() must hand out the week's one generator")
        symbols = [member.symbol for member in ctx.universe]
        picks = rng.choice(len(symbols), size=NAMES, replace=False)
        scores = {}
        for i in picks:
            sign = 1.0 if rng.random() < 0.5 else -1.0
            scores[symbols[int(i)]] = sign * float(rng.uniform(0.5, 2.0))
        stops = {symbol: float(rng.uniform(0.03, 0.2)) for symbol in scores}
        return t9sdk.make_valid(scores, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> Random:
    return Random()
