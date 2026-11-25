"""Fixture strategy (Task 16, R-STRATEGY-IDENTITY): folds its own identity into its book.

The module's ``__name__`` and ``__file__``, its code's file name and its source as
``inspect.getsource`` reads it are hashed, and the hash picks the ten names and their signs: the
books -- and the stream's sha -- agree across plain, bwrap and in-process runs only when the
identity does. With ``PARAMS["fail"]`` (filled in by a test) every decision raises from a marked
line instead, which the error week's traceback must show.
"""

from __future__ import annotations

import inspect
import zlib

import numpy as np
import t9sdk

PARAMS: dict = {}  # filled in by the test
NAMES = 10


class Identity:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        if PARAMS.get("fail"):
            raise RuntimeError("IDENTITY-FAILS")  # the line an error week's traceback shows
        code_file = Identity.decide.__code__.co_filename
        identity = [__name__, __file__, code_file, inspect.getsource(Identity)]
        rng = np.random.default_rng(zlib.crc32("|".join(identity).encode()))
        members = ctx.universe[:20]
        picks = rng.choice(len(members), size=NAMES, replace=False)
        scores = {members[int(i)].symbol: float(rng.choice((-1.0, 1.0))) for i in picks}
        return t9sdk.make_valid(scores, ctx.universe, n=NAMES, stops=0.1, weighting="equal")


def build_strategy() -> Identity:
    return Identity()
