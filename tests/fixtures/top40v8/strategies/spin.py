"""Fixture strategy (Task 16, ``DecisionStats``): burns a set amount of its own CPU per decision.

Each decision spins for ``PARAMS["seconds"]`` (filled in by the test) of process CPU time, by
``time.process_time``, then returns an equal-weight book of the ten largest names; with 0 seconds
it is all but idle.
"""

from __future__ import annotations

import time

import t8sdk

PARAMS: dict = {}  # filled in by the test


class Spin:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        end = time.process_time() + PARAMS["seconds"]
        while time.process_time() < end:
            pass
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t8sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy() -> Spin:
    return Spin()
