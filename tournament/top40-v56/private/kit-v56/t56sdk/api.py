from __future__ import annotations
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable
import numpy as np
import pandas as pd
BAR_FIELDS: tuple[str, ...] = ('open', 'high', 'low', 'close', 'volume', 'quote_volume', 'trades', 'taker_buy_volume', 'taker_buy_quote_volume')
OI_FIELDS: tuple[str, ...] = ('oi', 'oi_value')

@dataclass(frozen=True, slots=True)
class BookLimits:
    min_positions: int = 0
    max_positions: int = 20
    min_abs_weight: float = 0.0
    max_abs_weight: float = 0.3
    gross: float = 1.0
    gross_tolerance: float = 1e-09
    min_stop: float = 0.02
    max_stop: float = 0.3

@dataclass(frozen=True, slots=True)
class Member:
    symbol: str
    rank: int
    median_quote_volume: float

@dataclass(frozen=True, slots=True)
class Position:
    symbol: str
    weight: float
    stop: float

@dataclass(frozen=True, slots=True)
class Book:
    positions: tuple[Position, ...]

    def symbols(self) -> tuple[str, ...]:
        return tuple((position.symbol for position in self.positions))

    def as_rows(self) -> list[tuple[str, float, float]]:
        rows = [(position.symbol, position.weight, position.stop) for position in self.positions]
        return sorted(rows, key=lambda row: row[0])

@runtime_checkable
class WeekContext(Protocol):

    @property
    def decision_time(self) -> pd.Timestamp:
        pass

    @property
    def universe(self) -> tuple[Member, ...]:
        pass

    @property
    def account(self):
        pass

    @property
    def previous_book(self) -> Book | None:
        pass

    @property
    def limits(self) -> BookLimits:
        pass

    def rng(self) -> np.random.Generator:
        pass

    def bars(self, field: str, *, hours: int, symbols: Sequence[str] | None=None) -> pd.DataFrame:
        pass

    def funding(self, *, days: int, symbols: Sequence[str] | None=None) -> pd.DataFrame:
        pass

    def open_interest(self, field: str, *, hours: int, symbols: Sequence[str] | None=None) -> pd.DataFrame:
        raise ValueError('open interest is not available in this edition: the upstream source retains only 30 days of history, so no observation exists for any week of this calendar')

    def benchmark(self, role: Literal['BTC', 'ETH'], field: str, *, hours: int) -> pd.Series:
        pass

    def membership_history(self, *, weeks: int) -> pd.DataFrame:
        pass

    def notices(self) -> pd.DataFrame:
        pass

@runtime_checkable
class WeeklyStrategy(Protocol):

    def decide(self, ctx: WeekContext) -> Book:
        pass
