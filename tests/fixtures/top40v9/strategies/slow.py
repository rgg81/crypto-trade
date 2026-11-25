"""Fixture strategy (Task 16): never answers on some weeks, by the week number ``% 4``.

- 1: spins forever (only the CPU limit stops it);
- 2: sleeps for an hour, using no CPU (only the wall limit stops it);
- 0 and 3: an equal-weight book of the ten largest names.
"""

from __future__ import annotations

import time

import pandas as pd
import t9sdk

FIRST_MONDAY = pd.Timestamp("2020-01-06", tz="UTC")


def week(ctx: t9sdk.WeekContext) -> int:
    """Weeks since the first decision Monday, from ``decision_time``: the context has no week
    number of its own (R-NO-DECISION-INDEX), and the tests pick their Mondays by this one."""

    return (ctx.decision_time - FIRST_MONDAY) // pd.Timedelta(weeks=1)


class Slow:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        phase = week(ctx) % 4
        if phase == 1:
            while True:
                pass
        if phase == 2:
            time.sleep(3600)
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t9sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy() -> Slow:
    return Slow()
