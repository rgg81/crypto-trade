"""Fixture strategy (Task 16): floods stderr, by the week number ``% 4``.

Every decision writes 1 MiB to stderr. On phase 1 it then kills its own process (an ``error``
week, and a fresh worker for the next Monday); otherwise it returns an equal-weight book of the
ten largest names. The broker caps what it keeps of each worker's stderr, and must keep draining
past the cap, so the worker never blocks on a full pipe.
"""

from __future__ import annotations

import os
import sys

import pandas as pd
import t9sdk

LINE = "x" * 1023 + "\n"


FIRST_MONDAY = pd.Timestamp("2020-01-06", tz="UTC")


def week(ctx: t9sdk.WeekContext) -> int:
    """Weeks since the first decision Monday, from ``decision_time``: the context has no week
    number of its own (R-NO-DECISION-INDEX), and the tests pick their Mondays by this one."""

    return (ctx.decision_time - FIRST_MONDAY) // pd.Timedelta(weeks=1)


class Floods:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        sys.stderr.write(LINE * 1024)
        sys.stderr.flush()
        if week(ctx) % 4 == 1:
            os._exit(9)
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t9sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy() -> Floods:
    return Floods()
