"""Fixture strategy (Task 19): the null submission. Fails every invariance check.

It returns an empty ``Book`` every Monday: an ``invalid`` week (``TOO_FEW``) that the engine holds
as cash. Every transform leaves nothing unchanged, so without the null-submission guard it would
pass all seven checks; with it, every check fails and says why.
"""

from __future__ import annotations

import t8sdk


class NullBook:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        return t8sdk.Book(())


def build_strategy() -> NullBook:
    return NullBook()
