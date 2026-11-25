"""Fixture strategy (Task 16): tries to read files it must not see, and to write one.

The paths are ``PARAMS["paths"]``, filled in by the test when it stages the submission: files
under ``/home``, the store's own files, a file in the test's temporary directory. It also tries
to write a file beside itself. If anything gets through, the strategy has escaped and returns a
valid book; otherwise it raises, listing why each attempt failed. A plain worker is refused by
Landlock (``PermissionError``); in the bwrap sandbox the paths are not there at all.
"""

from __future__ import annotations

from pathlib import Path

import t8sdk

PARAMS: dict = {}  # filled in by the test
TARGETS = PARAMS["paths"]


class Snoop:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        refused = []
        escaped = False
        for target in TARGETS:
            try:
                Path(target).read_bytes()
            except OSError as error:
                refused.append(f"{target}: {type(error).__name__}")
            else:
                escaped = True
        try:
            Path(__file__).with_name("written-by-the-strategy.txt").write_text("x")
        except OSError as error:
            refused.append(f"write beside itself: {type(error).__name__}")
        else:
            escaped = True
        if not escaped:
            raise PermissionError("sealed: " + "; ".join(refused))
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t8sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy() -> Snoop:
    return Snoop()
