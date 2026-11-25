"""Fixture strategy (Task 16, Task 20's hooks): says on stderr the moment its file starts to run.

Its first statement writes ``SENTINEL-STRATEGY-RAN`` to stderr, so a test can tell whether any
strategy byte ran at all; then it decides an equal-weight book of the ten largest names.
"""

import sys

sys.stderr.write("SENTINEL-STRATEGY-RAN\n")
sys.stderr.flush()

import t8sdk  # noqa: E402  (after the sentinel on purpose)


class Sentinel:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t8sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy() -> Sentinel:
    return Sentinel()
