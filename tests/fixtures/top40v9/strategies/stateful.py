"""Fixture strategy (Task 16): state carried across Mondays, and a deliberate invalid week.

It keeps an exponential average of weekly momentum and a decision counter, and both shape the
book. Every the week number ``% 5 == 3`` it returns an empty (invalid) book on purpose; on every
other week it checks that ``ctx.previous_book`` is the last *valid* book it returned -- the
invalid one must never come back -- and raises if not.
"""

from __future__ import annotations

import pandas as pd
import t9sdk

FIRST_MONDAY = pd.Timestamp("2020-01-06", tz="UTC")


def week(ctx: t9sdk.WeekContext) -> int:
    """Weeks since the first decision Monday, from ``decision_time``: the context has no week
    number of its own (R-NO-DECISION-INDEX), and the tests pick their Mondays by this one."""

    return (ctx.decision_time - FIRST_MONDAY) // pd.Timedelta(weeks=1)


class Stateful:
    def __init__(self) -> None:
        self.average = None
        self.decisions = 0
        self.last_valid: t9sdk.Book | None = None

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        self.decisions += 1
        if ctx.previous_book != self.last_valid:
            raise AssertionError(
                f"previous_book is not the last valid book at {ctx.decision_time}: "
                f"{ctx.previous_book} != {self.last_valid}"
            )
        close = ctx.bars("close", hours=24 * 7)
        momentum = t9sdk.log_returns(close).sum(min_count=24)
        if self.average is None:
            self.average = momentum
        else:
            self.average = 0.5 * self.average.reindex(momentum.index).fillna(0.0) + 0.5 * momentum
        if week(ctx) % 5 == 3:
            return t9sdk.Book(())
        names = 10 + self.decisions % 5
        stop = 0.05 + 0.01 * (self.decisions % 3)
        book = t9sdk.make_valid(self.average, ctx.universe, n=names, stops=stop)
        self.last_valid = book
        return book


def build_strategy() -> Stateful:
    return Stateful()
