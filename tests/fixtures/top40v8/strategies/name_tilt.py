"""Fixture strategy (Task 19): a rank book whose sizes lean on a hash of each name. Fails
``pseudonymise``.

It holds the same 12 names as an equal-weight momentum book -- the selection never sees a name --
and then sizes each by ``1 + 0.002 * h(name)``, where ``h`` is a fixed hash of the symbol's
spelling in [-1, 1]. Renamed, every size moves by about 1e-4 while the symbol set stays put: a real
dependence on names, far beyond ``POLICY.invariance.book_tolerance`` (1e-9) and below what a loose
tolerance (1e-3) would see.
"""

from __future__ import annotations

import math
import zlib

import t8sdk

HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
NAMES = 12
TILT = 0.002


class NameTilt:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        returns = t8sdk.log_returns(ctx.bars("close", hours=HOURS))
        score = t8sdk.xs_rank(returns.sum(min_count=MINIMUM_HOURS)).fillna(0.5) - 0.5
        stops = 0.04 + 0.08 * t8sdk.xs_rank(returns.std()).fillna(0.5)
        book = t8sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")
        sizes = {
            p.symbol: math.copysign(1.0 + TILT * _spelling(p.symbol), p.weight)
            for p in book.positions
        }
        chosen = {p.symbol: p.stop for p in book.positions}
        return t8sdk.make_valid(sizes, ctx.universe, n=NAMES, stops=chosen)


def _spelling(symbol: str) -> float:
    """A fixed number in [-1, 1] from the symbol's spelling."""

    return zlib.crc32(symbol.encode()) / 2**31 - 1.0


def build_strategy() -> NameTilt:
    return NameTilt()
