"""The strategy API: the values a strategy receives and returns, and the weekly context protocol.

A strategy module defines ``build_strategy(configuration) -> WeeklyStrategy``. Once per Monday its
``decide(ctx)`` receives a causal ``WeekContext`` and returns a ``Book``: zero through twenty
universe symbols, each with a signed weight and a stop distance, and the absolute weights summing
to at most 1. Cash and reduced exposure are valid.
"""

# Organizer note: this package is copied verbatim into every team kit as the top-level package
# ``t9sdk``. It must import only the standard library, numpy, pandas and pyarrow (never
# ``crypto_trade``), and every import between its modules must be relative.

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

import numpy as np
import pandas as pd

BAR_FIELDS: tuple[str, ...] = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "trades",
    "taker_buy_volume",
    "taker_buy_quote_volume",
)
"""The fields of the 1h last-price bars that ``WeekContext.bars`` serves."""

OI_FIELDS: tuple[str, ...] = ("oi", "oi_value")
"""The fields of the hourly open-interest buckets that ``WeekContext.open_interest`` serves."""


# The defaults are literals because the SDK may not import the policy module; they mirror
# ``policy.POLICY.limits`` field for field, and a test asserts the two agree.
@dataclass(frozen=True, slots=True)
class BookLimits:
    """The rules every weekly book must satisfy. Every bound is inclusive.

    - ``min_positions`` .. ``max_positions`` unique symbols, all from this week's universe;
    - each ``min_abs_weight <= |weight| <= max_abs_weight``;
    - ``sum(|weight|) <= gross + gross_tolerance``;
    - each ``min_stop <= stop <= max_stop``.
    """

    min_positions: int = 0
    max_positions: int = 20
    min_abs_weight: float = 0.0
    max_abs_weight: float = 0.30
    gross: float = 1.0
    gross_tolerance: float = 1e-9
    min_stop: float = 0.02
    max_stop: float = 0.30


@dataclass(frozen=True, slots=True)
class Member:
    """One member of the week's universe: its symbol, its rank (1 = the largest) and the 90-day
    median daily quote volume the rank comes from."""

    symbol: str
    rank: int
    median_quote_volume: float


@dataclass(frozen=True, slots=True)
class Position:
    """One position of a book.

    ``weight`` is signed: positive is long, negative is short, and ``|weight|`` is the fraction of
    equity. ``stop`` is the stop distance ``d`` from the Monday entry price: a long stops out at
    ``P * (1 - d)`` and a short at ``P * (1 + d)``.
    """

    symbol: str
    weight: float
    stop: float


@dataclass(frozen=True, slots=True)
class Book:
    """A weekly book: a tuple of ``Position``, one per symbol. Build it with ``make_valid`` or check
    it with ``validate_book``."""

    positions: tuple[Position, ...]

    def symbols(self) -> tuple[str, ...]:
        """The symbols, in the order of ``positions``."""

        return tuple(position.symbol for position in self.positions)

    def as_rows(self) -> list[tuple[str, float, float]]:
        """``(symbol, weight, stop)`` per position, sorted by symbol."""

        rows = [(position.symbol, position.weight, position.stop) for position in self.positions]
        return sorted(rows, key=lambda row: row[0])


@runtime_checkable
class WeekContext(Protocol):
    """What a strategy sees at one Monday decision. Everything is read-only and causal: only rows
    that were final and available by ``decision_time`` are served (the last 1h bar, opened an hour
    before, becomes available exactly then), and the clock is never readable.

    Every windowed answer has the shape of its request, never of the data: an hourly frame holds
    exactly ``hours`` rows, NaN where there is no data, before the data starts included; funding,
    membership history and notices cover exactly their time window. A window reaches back at most
    17520 hours (bars, OI, benchmarks), 730 days (funding) or 104 weeks (membership history;
    notices always cover 104 weeks); a longer request is refused with ``DataRequestError`` of kind
    ``LookbackLimitError``."""

    @property
    def decision_time(self) -> pd.Timestamp:
        """This decision's Monday, 00:00 UTC."""

    @property
    def universe(self) -> tuple[Member, ...]:
        """This week's members in rank order: the only symbols a book may name this week."""

    @property
    def account(self):
        """Actual causal account snapshot as of decision_time."""

    @property
    def previous_book(self) -> Book | None:
        """This strategy's previous valid book, or None. Never fills or P&L."""

    @property
    def limits(self) -> BookLimits:
        """The book rules in force."""

    def rng(self) -> np.random.Generator:
        """The week's random generator: one object per decision, seeded from the run's fixed seed
        and this week's universe -- its ranks and median quote volumes, no names, no dates -- so
        every replay of this week draws the same numbers. Neither the context nor its seed holds a
        week number."""

    def bars(self, field: str, *, hours: int, symbols: Sequence[str] | None = None) -> pd.DataFrame:
        """One ``BAR_FIELDS`` field as a wide frame of 1h bars.

        The index is the hourly ``open_time`` (UTC) of exactly the last ``hours`` hours strictly
        before ``decision_time`` -- always ``hours`` rows, ending at ``decision_time - 1h``; the
        columns are ``symbols`` (default: the universe in rank order). NaN means no bar in that
        hour, including hours before the data starts. A 1h bar opened at ``h`` is available from
        ``h + 1h``. ``hours`` is at most 17520 (two years); more is refused.
        """

    def funding(self, *, days: int, symbols: Sequence[str] | None = None) -> pd.DataFrame:
        """Funding events of the last ``days`` days as a long frame with the columns
        ``funding_time, symbol, rate, mark_price, interval_hours``: every event with
        ``decision_time - days <= funding_time < decision_time``. The window is fixed; how many
        events fall inside it is data. ``days`` is at most 730; more is refused."""

    def open_interest(
        self, field: str, *, hours: int, symbols: Sequence[str] | None = None
    ) -> pd.DataFrame:
        """One ``OI_FIELDS`` field as a wide frame of hourly buckets: exactly ``hours`` rows,
        ending at the last bucket whose ``available_time < decision_time`` (a bucket for hour
        ``h`` is available at ``h + 1h + 10min``, so the last is ``decision_time - 2h``). NaN
        means no observation, including hours before the data starts. ``hours`` is at most
        17520; more is refused."""

    def benchmark(self, role: Literal["BTC", "ETH"], field: str, *, hours: int) -> pd.Series:
        """One bar field of the BTC or ETH benchmark over exactly the last ``hours`` hours,
        indexed by hourly ``open_time``, as ``bars`` serves it (NaN before the data starts; at
        most 17520 hours). Served whether or not the benchmark is in this week's universe."""

    def membership_history(self, *, weeks: int) -> pd.DataFrame:
        """Universe membership of the last ``weeks`` Mondays, this one included, as a long frame
        with the columns ``week, symbol, rank, median_quote_volume``. The window of Mondays is
        fixed; its rows are data (none for a Monday before the data starts). ``weeks`` is at
        most 104; more is refused."""

    def notices(self) -> pd.DataFrame:
        """Lifecycle notices announced in the 104 weeks before ``decision_time``
        (``decision_time - 104 weeks <= announced_at < decision_time``), with the columns
        ``notice_id, symbol, kind, announced_at, settlement_at``."""


@runtime_checkable
class WeeklyStrategy(Protocol):
    """A strategy. The strategy module defines ``build_strategy() -> WeeklyStrategy``, called once;
    ``decide`` is then called once per Monday, in date order."""

    def decide(self, ctx: WeekContext) -> Book:
        """This week's book."""
