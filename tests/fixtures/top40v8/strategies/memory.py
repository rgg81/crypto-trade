"""Fixture strategy (Task 16, R-WORKER-MEMORY): runs into the worker's memory cap, by
the week number ``% 4``.

- 1: asks numpy for twice the cap in one array (a clean ``MemoryError``);
- 2: hoards 16 MiB arrays on the strategy object until an allocation fails -- never more than
  twice the cap in all -- so the memory stays taken: only a fresh worker gets it back;
- 0 and 3: an equal-weight book of the ten largest names -- after checking that the hoard is
  empty, which proves the worker that hoarded was replaced.

The cap is read from ``RLIMIT_AS``. With no cap in force the strategy raises at once instead of
allocating, so a broken cap fails the test rather than the host.
"""

from __future__ import annotations

import resource

import numpy as np
import pandas as pd
import t8sdk

CHUNK = 16 * 2**20


FIRST_MONDAY = pd.Timestamp("2020-01-06", tz="UTC")


def week(ctx: t8sdk.WeekContext) -> int:
    """Weeks since the first decision Monday, from ``decision_time``: the context has no week
    number of its own (R-NO-DECISION-INDEX), and the tests pick their Mondays by this one."""

    return (ctx.decision_time - FIRST_MONDAY) // pd.Timedelta(weeks=1)


class Memory:
    def __init__(self) -> None:
        self.hoard: list[np.ndarray] = []

    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        phase = week(ctx) % 4
        if phase in (1, 2):
            cap, _ = resource.getrlimit(resource.RLIMIT_AS)
            if cap == resource.RLIM_INFINITY:
                raise AssertionError("no address-space cap is in force")
            if phase == 1:
                np.ones(2 * cap // 8)
            else:
                for _ in range(2 * cap // CHUNK):
                    self.hoard.append(np.ones(CHUNK // 8))
            raise AssertionError("allocated twice the cap without a MemoryError")
        if self.hoard:
            raise AssertionError("the hoard survived: the worker that hoarded was not replaced")
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t8sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy() -> Memory:
    return Memory()
