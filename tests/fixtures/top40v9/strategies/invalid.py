"""Fixture strategy (Task 16): returns books that break the rules, by the week number ``% 2``.

- 0: a ``Book`` of three universe names plus one unknown name, each at weight 0.2 with a 0.5 stop:
  ``TOO_FEW``, ``NOT_IN_UNIVERSE``, ``GROSS`` (0.8) and ``STOP_RANGE``;
- 1: a dict, which is not a ``Book`` at all: ``NOT_A_BOOK``.
"""

from __future__ import annotations

import pandas as pd
import t9sdk

UNKNOWN = "NOTLISTEDUSDT"


FIRST_MONDAY = pd.Timestamp("2020-01-06", tz="UTC")


def week(ctx: t9sdk.WeekContext) -> int:
    """Weeks since the first decision Monday, from ``decision_time``: the context has no week
    number of its own (R-NO-DECISION-INDEX), and the tests pick their Mondays by this one."""

    return (ctx.decision_time - FIRST_MONDAY) // pd.Timedelta(weeks=1)


class Invalid:
    def decide(self, ctx: t9sdk.WeekContext) -> object:
        symbols = [member.symbol for member in ctx.universe]
        if week(ctx) % 2 == 0:
            names = [*symbols[:3], UNKNOWN]
            return t9sdk.Book(tuple(t9sdk.Position(name, 0.2, 0.5) for name in names))
        return {"weights": {symbols[0]: 1.0}}


def build_strategy() -> Invalid:
    return Invalid()
