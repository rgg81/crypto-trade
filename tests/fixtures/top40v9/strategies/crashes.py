"""Fixture strategy (Task 16): fails on purpose, by the week number ``% 4``.

- 1: raises ``ValueError`` (the worker survives and reports the traceback);
- 2: kills its own process with ``os._exit(7)`` (the broker sees the worker die);
- 0 and 3: an equal-weight book of the ten largest names.

Never run it in-process: ``os._exit`` would end the calling process.
"""

from __future__ import annotations

import os

import pandas as pd
import t9sdk

FIRST_MONDAY = pd.Timestamp("2020-01-06", tz="UTC")


def week(ctx: t9sdk.WeekContext) -> int:
    """Weeks since the first decision Monday, from ``decision_time``: the context has no week
    number of its own (R-NO-DECISION-INDEX), and the tests pick their Mondays by this one."""

    return (ctx.decision_time - FIRST_MONDAY) // pd.Timedelta(weeks=1)


class Crashes:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        phase = week(ctx) % 4
        if phase == 1:
            raise ValueError(f"boom at decision {week(ctx)}")
        if phase == 2:
            os._exit(7)
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t9sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy() -> Crashes:
    return Crashes()
