"""Fixture strategy (Task 16): ``build_strategy()`` never returns; it spins.

The start of a worker runs under the decision limits, so the Monday is a ``timeout`` week: the
strategy overran, the launcher did not.
"""

from __future__ import annotations


def build_strategy() -> object:
    while True:
        pass
