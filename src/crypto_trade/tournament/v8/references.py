"""Top-40 V8 reference books and degenerate probes (spec §6, §9; plan Task 15).

Trivial strategies that are never ranked and can never win, but are scored on every window beside
the teams, so every rank sits next to what doing nothing clever earns there.

References (spec §9). The third, BTC buy and hold, is only the tearsheet's benchmark: its daily
returns come from ``tearsheet.daily_returns_from_prices`` over BTC's 1h opens at each day's 00:00.

- ``ref-long-top10``: the universe's ranks 1 to 10 long, 10 % each, stop 0.10.
- ``ref-long-top20``: ranks 1 to 20 long, 5 % each, stop 0.30. This is also the spec's
  all-minimum long probe: every weight on the floor.

Degenerate probes (spec §6), published at the freeze:

- ``probe-min-tight``: the all-minimum long book with the tightest stop. Ranks 1 to 20 long, 5 %
  each, stop 0.02.
- ``probe-neutral``: ranks 1 to 10 long and the universe's last 10 ranks short, 5 % each, stop
  0.30.
- ``probe-random``: from ``ctx.rng()``, in this order: a size n, uniform over the sizes the limits
  allow that the universe can fill (10 to 20 on a full universe); n distinct members, uniform by
  rank position; one random sign each. Then ``make_valid`` with equal weights and stop 0.15.

They are written against the strategy SDK only, the way a team writes a strategy, and run
organizer-side in process over the same weekly contexts the teams get. They read the week's
universe (by rank), its limits and its random generator, and nothing else: no market data, no
clock, no symbol or date literal.

This module itself is never source-reviewed: it imports the SDK under the organizer's package
name, which a submission may not. ``test_v8_references.py`` checks its imports and literals with
its own AST rules, an approximation of the review. The real source review and the full integrity
(the invariance suite included) run on each book's staged strategy file
(``calibration.reference_source``): in Task 37's calibration, and in its tests.

Each book's numbers are its definition and are held here as literals rather than read from the
policy. A reference is a fixed point that every team is measured against, and an SDK-only strategy
cannot import the policy anyway. A test checks that each still sits where its name says inside
``POLICY.limits``. Every book is checked against ``ctx.limits`` before it is returned.

A week whose universe is too small for a book raises ``BookInvalid`` with a single ``TOO_FEW``
violation. This is the degenerate-week behaviour any strategy has: official runs record a cash
week.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar

from crypto_trade.tournament.v8.sdk import (
    Book,
    BookInvalid,
    Member,
    Position,
    Violation,
    WeekContext,
    make_valid,
    validate_book,
)


class _RankBook:
    """An equal-size book on fixed rank slices: the ``longs`` best ranks long and the universe's
    ``shorts`` last ranks short, each at ``|weight|`` with the stop distance ``stop``. The book
    depends on the universe's ranks alone."""

    longs: ClassVar[int]
    shorts: ClassVar[int]
    weight: ClassVar[float]
    stop: ClassVar[float]

    def decide(self, ctx: WeekContext) -> Book:
        members = _by_rank(ctx.universe)
        _require(len(members), self.longs + self.shorts, type(self).__name__)
        long_side = members[: self.longs]
        short_side = members[len(members) - self.shorts :]
        positions = [Position(m.symbol, self.weight, self.stop) for m in long_side]
        positions += [Position(m.symbol, -self.weight, self.stop) for m in short_side]
        positions.sort(key=lambda position: position.symbol)
        return validate_book(Book(tuple(positions)), ctx.universe, ctx.limits)


class RefLongTop10(_RankBook):
    """Reference: ranks 1 to 10 long, 10 % each, stop 0.10."""

    longs = 10
    shorts = 0
    weight = 0.10
    stop = 0.10


class RefLongTop20(_RankBook):
    """Reference: ranks 1 to 20 long, 5 % each, stop 0.30 (the all-minimum long book)."""

    longs = 20
    shorts = 0
    weight = 0.05
    stop = 0.30


class ProbeAllMinimumTight(_RankBook):
    """Probe: the all-minimum long book with the tightest stop. Ranks 1 to 20 long, 5 % each,
    stop 0.02."""

    longs = 20
    shorts = 0
    weight = 0.05
    stop = 0.02


class ProbeNeutral(_RankBook):
    """Probe: ranks 1 to 10 long and the universe's last 10 ranks short, 5 % each, stop 0.30."""

    longs = 10
    shorts = 10
    weight = 0.05
    stop = 0.30


class ProbeRandom:
    """Probe: a seeded random book, a fixed function of ``ctx.rng()`` and the universe.

    The generator draws, in this order: the size n, uniform over ``min_positions`` to the smaller
    of ``max_positions`` and the universe size; n distinct members, uniform over rank positions;
    one sign each, -1 or +1 with equal chance. ``make_valid`` then sizes them equally with stop
    0.15. ``ctx.rng()`` is called once per decision, so a replay of the week draws the same book.
    """

    stop: ClassVar[float] = 0.15

    def decide(self, ctx: WeekContext) -> Book:
        members = _by_rank(ctx.universe)
        limits = ctx.limits
        _require(len(members), limits.min_positions, type(self).__name__)
        largest = min(limits.max_positions, len(members))
        rng = ctx.rng()
        n = int(rng.integers(limits.min_positions, largest, endpoint=True))
        picks = rng.choice(len(members), size=n, replace=False)
        signs = rng.choice((-1.0, 1.0), size=n)
        scores = {members[int(i)].symbol: float(sign) for i, sign in zip(picks, signs, strict=True)}
        return make_valid(
            scores, ctx.universe, n=n, stops=self.stop, limits=limits, weighting="equal"
        )


def _by_rank(universe: Sequence[Member]) -> list[Member]:
    """The members in rank order. ``ctx.universe`` already lists them so; sorting by rank keeps the
    books independent of the order a context lists its members in."""

    return sorted(universe, key=lambda member: member.rank)


def _require(have: int, need: int, book: str) -> None:
    """Refuse a universe too small for the book: a single ``TOO_FEW`` violation."""

    if have < need:
        detail = f"the universe has {have} members; {book} needs {need}"
        raise BookInvalid((Violation("TOO_FEW", detail),))


REFERENCES = {"ref-long-top10": RefLongTop10, "ref-long-top20": RefLongTop20}
"""The reference books: never ranked, never winnable, scored on every window."""

PROBES = {
    "probe-min-tight": ProbeAllMinimumTight,
    "probe-neutral": ProbeNeutral,
    "probe-random": ProbeRandom,
}
"""The degenerate probes, published at the freeze."""

__all__ = [
    "PROBES",
    "REFERENCES",
    "ProbeAllMinimumTight",
    "ProbeNeutral",
    "ProbeRandom",
    "RefLongTop10",
    "RefLongTop20",
]
