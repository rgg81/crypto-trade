"""Fixture strategy (Task 16): asks for a symbol that is not exposed at the decision time.

The symbol is ``PARAMS["symbol"]``, filled in by the test when it stages the submission (a
submission directory holds ``strategy.py`` alone): a real symbol of the store that has not
listed, joined the universe or been noticed yet. The broker must refuse
the request, and the strategy does not catch the refusal, so the week is an error.
"""

from __future__ import annotations

import t9sdk

PARAMS: dict = {}  # filled in by the test
TARGET = PARAMS["symbol"]


class Unexposed:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        ctx.bars("close", hours=24, symbols=[ctx.universe[0].symbol, TARGET])
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t9sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy() -> Unexposed:
    return Unexposed()
