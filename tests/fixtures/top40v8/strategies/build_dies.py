"""Fixture strategy (Task 16): ``build_strategy()`` kills its own process.

The worker was already up, so the death is the strategy's: an ``error`` week, and the next Monday
starts a fresh worker (which dies the same way). Never run it in-process.
"""

from __future__ import annotations

import os


def build_strategy() -> object:
    os._exit(4)
