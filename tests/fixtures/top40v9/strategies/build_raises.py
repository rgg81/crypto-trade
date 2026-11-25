"""Fixture strategy (Task 16): ``build_strategy()`` raises.

The worker came up (the interpreter, the SDK and the launcher all work), so this is the
strategy's failure: an ``error`` week with the traceback, every Monday, never a launcher fault.
"""

from __future__ import annotations


def build_strategy() -> object:
    raise ValueError("this strategy cannot be built")
