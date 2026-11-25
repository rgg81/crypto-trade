"""Fixture strategy (Task 16, R-WORKER-MEMORY): reports the address-space cap it runs under.

Every decision raises ``RuntimeError("RLIMIT_AS=<soft>:<hard>")``, so the week's detail shows
the limits the worker really has.
"""

from __future__ import annotations

import resource

import t9sdk


class Limits:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        raise RuntimeError(f"RLIMIT_AS={soft}:{hard}")


def build_strategy() -> Limits:
    return Limits()
