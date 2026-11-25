"""Fixture strategy (Task 16, R-RNG-FROM-DATA): tries to read the week number off ``ctx.rng()``.

It knows the run's seed (the seed is public; ``PARAMS`` is filled in by the test) and tabulates
the first draw of every generator a week index from 0 to 1000 could seed -- the index alone, the
seed plus the index, and ``[seed, index]`` or ``[index, seed]`` as entropy -- then raises
``RuntimeError("RECOVER <json>")`` with this week's first draw and every ``[scheme, index]``
whose first draw equals it. With the generator seeded from the universe there is none.
"""

from __future__ import annotations

import json

import numpy as np
import t9sdk

PARAMS: dict = {}  # filled in by the test
SPAN = range(1001)


def schemes(seed: int) -> dict:
    return {
        "index": lambda i: i,
        "seed+index": lambda i: seed + i,
        "[seed, index]": lambda i: [seed, i],
        "[index, seed]": lambda i: [i, seed],
    }


def first_draws(seed: int) -> dict[float, list]:
    table: dict[float, list] = {}
    for name, entropy in schemes(seed).items():
        for i in SPAN:
            table.setdefault(np.random.default_rng(entropy(i)).random(), []).append([name, i])
    return table


class Recover:
    def __init__(self) -> None:
        self.table = first_draws(PARAMS["seed"])

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        first = ctx.rng().random()
        found = {"first": first.hex(), "matches": self.table.get(first, [])}
        raise RuntimeError("RECOVER " + json.dumps(found))


def build_strategy() -> Recover:
    return Recover()
