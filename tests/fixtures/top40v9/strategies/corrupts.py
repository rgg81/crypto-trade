"""Fixture strategy (Task 16): writes garbage into the protocol, by the week number ``% 3``.

On phase 1 it writes a frame header claiming 4 GiB to every file descriptor from 3 up, which
includes the worker's private copy of the real stdout. The broker must call that a protocol
violation (an error week), kill the worker and start a fresh one for the next Monday. Other weeks
return an equal-weight book of the ten largest names.
"""

from __future__ import annotations

import os

import pandas as pd
import t9sdk

GARBAGE = b"\xff\xff\xff\xffgarbage"


FIRST_MONDAY = pd.Timestamp("2020-01-06", tz="UTC")


def week(ctx: t9sdk.WeekContext) -> int:
    """Weeks since the first decision Monday, from ``decision_time``: the context has no week
    number of its own (R-NO-DECISION-INDEX), and the tests pick their Mondays by this one."""

    return (ctx.decision_time - FIRST_MONDAY) // pd.Timedelta(weeks=1)


class Corrupts:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        if week(ctx) % 3 == 1:
            for fd in range(3, 64):
                try:
                    os.write(fd, GARBAGE)
                except OSError:
                    pass
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t9sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy() -> Corrupts:
    return Corrupts()
