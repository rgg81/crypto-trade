"""The market the V9 engine trades on (spec §4, §5; plan Task 13).

One contiguous UTC hour grid of 1h last-price bars for a fixed set of symbols, plus the events the
engine needs inside it:

- funding events, each charged in the hour it falls in (``funding_hour`` is an index into
  ``hours``; build it with ``floor_hour_index``);
- delisting exits (``DelistingExit``), with the 1m bars of their notice (``MinuteWindow``) when
  they exist;
- no-notice terminations: the last real bar of a contract that stopped trading without a notice.

``traded[k, s]`` is the only test of whether bar ``(k, s)`` happened: a missing bar and a
zero-volume placeholder are both untraded, whatever prices they carry. Every traded bar must be a
real bar (finite positive OHLC with low <= open, close <= high). The constructor checks this and
everything else it can, so a loader bug fails here and not as a silently wrong fill.
"""

from __future__ import annotations

import dataclasses
import math
import types
from collections.abc import Mapping

import numpy as np
import pandas as pd

_HOUR = pd.Timedelta(hours=1)


def aware_utc(value: object, name: str = "time") -> pd.Timestamp:
    """``value`` as a UTC timestamp with microsecond unit. Naive and non-timestamp values are
    refused: an engine input with no time zone is a loader bug, not something to guess about."""

    if not isinstance(value, pd.Timestamp) or value is pd.NaT:
        raise TypeError(f"{name} must be a pandas Timestamp, got {type(value).__name__}: {value!r}")
    if value.tzinfo is None:
        raise ValueError(f"{name} {value} is naive; engine times are UTC")
    try:
        return value.tz_convert("UTC").as_unit("us", round_ok=False)
    except ValueError as error:
        raise ValueError(f"{name} {value} has sub-microsecond precision") from error


def _readonly(array: np.ndarray) -> np.ndarray:
    view = array.view()
    view.flags.writeable = False
    return view


def _minute_times(values: object) -> np.ndarray:
    """1m open times as ``datetime64[us]`` (UTC). Tz-aware values are converted; a numpy datetime64
    array is read as UTC (numpy has no time zones). Integers are refused: their unit is a guess."""

    array = np.asarray(values)
    if array.dtype.kind in "iuf":
        raise TypeError("MinuteWindow.open_time must be timestamps, not numbers of unknown unit")
    if array.dtype.kind == "M":
        return array.astype("datetime64[us]")
    index = pd.DatetimeIndex(values)
    if index.tz is None:
        raise ValueError("MinuteWindow.open_time is naive; pass tz-aware UTC times")
    return index.tz_convert("UTC").tz_localize(None).as_unit("us").to_numpy()


def _to_datetime64(t: pd.Timestamp) -> np.datetime64:
    return np.datetime64(t.value // 1000, "us")  # .value is UTC nanoseconds for an aware stamp


def floor_hour_index(hours: pd.DatetimeIndex, times: object) -> np.ndarray:
    """The index into ``hours`` of the hour each of ``times`` falls in (its floor hour).

    Funding timestamps carry millisecond jitter (``08:00:00.005``); each event belongs to exactly
    one hour, its floor. Raises ``KeyError`` when a floor hour is not on the grid.
    """

    index = pd.DatetimeIndex(times)
    if index.tz is None:
        raise ValueError("floor_hour_index() needs tz-aware times")
    floors = index.tz_convert("UTC").floor("h")
    positions = pd.DatetimeIndex(hours).get_indexer(floors)
    if (positions < 0).any():
        missing = floors[positions < 0]
        raise KeyError(f"{len(missing)} floor hours are not on the grid, first {missing[0]}")
    return positions.astype(np.int64)


@dataclasses.dataclass(frozen=True)
class DelistingExit:
    """One delisting notice for one symbol, as the engine needs it.

    ``exit_time`` is when the organizer's exit order goes in (``announced_at`` + the latency). The
    exit fills at ``exit_price``, the open of the first traded 1m bar at or after ``exit_time``, or
    ``None`` when no such bar is known. ``settlement_at`` is when the contract settles, if known.
    """

    notice_id: str
    symbol: str
    announced_at: pd.Timestamp
    exit_time: pd.Timestamp
    exit_price: float | None
    settlement_at: pd.Timestamp | None

    def __post_init__(self) -> None:
        if not (isinstance(self.notice_id, str) and self.notice_id):
            raise ValueError(f"DelistingExit needs a notice id, got {self.notice_id!r}")
        if not (isinstance(self.symbol, str) and self.symbol):
            raise ValueError(f"DelistingExit needs a symbol, got {self.symbol!r}")
        object.__setattr__(self, "announced_at", aware_utc(self.announced_at, "announced_at"))
        object.__setattr__(self, "exit_time", aware_utc(self.exit_time, "exit_time"))
        if self.exit_time < self.announced_at:
            raise ValueError(f"{self.notice_id}: exit_time is before announced_at")
        if self.exit_price is not None:
            price = float(self.exit_price)
            if not (math.isfinite(price) and price > 0.0):
                raise ValueError(f"{self.notice_id}: exit price {self.exit_price!r}")
            object.__setattr__(self, "exit_price", price)
        if self.settlement_at is not None:
            object.__setattr__(
                self, "settlement_at", aware_utc(self.settlement_at, "settlement_at")
            )


@dataclasses.dataclass(frozen=True, eq=False)
class MinuteWindow:
    """The 1m bars of one notice for one symbol, in time order. ``open_time`` is stored as
    ``datetime64[us]`` (UTC); a bar with ``trades == 0`` never traded."""

    notice_id: str
    symbol: str
    open_time: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    trades: np.ndarray

    def __post_init__(self) -> None:
        times = _minute_times(self.open_time)
        if times.ndim != 1:
            raise ValueError(f"{self.notice_id}: open_time must be one-dimensional")
        if times.size and not (np.diff(times) > np.timedelta64(0, "us")).all():
            raise ValueError(f"{self.notice_id}: 1m open times must strictly increase")
        object.__setattr__(self, "open_time", _readonly(times))
        for name in ("open", "high", "low", "trades"):
            values = np.asarray(getattr(self, name), dtype=np.float64)
            if values.shape != times.shape:
                raise ValueError(
                    f"{self.notice_id}: {name} has shape {values.shape}, not {times.shape}"
                )
            object.__setattr__(self, name, _readonly(values))
        traded = self.trades > 0
        o, h, lo = self.open[traded], self.high[traded], self.low[traded]
        ok = np.isfinite(o) & np.isfinite(h) & np.isfinite(lo) & (lo > 0) & (lo <= o) & (o <= h)
        if not ok.all():
            raise ValueError(f"{self.notice_id} {self.symbol}: a traded 1m bar is not a real bar")


@dataclasses.dataclass(frozen=True, eq=False)
class MarketData:
    """Bars and events on one contiguous hour grid. Arrays are ``(len(hours), len(symbols))``.

    ``funding_hour[i]`` and ``funding_symbol[i]`` index ``hours`` and ``symbols``; a non-finite
    ``funding_mark[i]`` means the mark is unknown (the engine falls back to the open, then the last
    traded close). ``terminations`` maps a symbol to the hour of its last real bar when it stopped
    trading without a notice.
    """

    hours: pd.DatetimeIndex
    symbols: tuple[str, ...]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    quote_volume: np.ndarray
    traded: np.ndarray
    funding_hour: np.ndarray
    funding_symbol: np.ndarray
    funding_rate: np.ndarray
    funding_mark: np.ndarray
    exits: tuple[DelistingExit, ...]
    minutes: tuple[MinuteWindow, ...]
    terminations: Mapping[str, pd.Timestamp]
    unobserved: tuple[Mapping[str, object], ...] = ()

    _symbol_index: dict[str, int] = dataclasses.field(init=False, repr=False)
    _funding_order: np.ndarray = dataclasses.field(init=False, repr=False)
    _funding_sorted_hours: np.ndarray = dataclasses.field(init=False, repr=False)
    _exits_at: dict[tuple[int, int], tuple[DelistingExit, ...]] = dataclasses.field(
        init=False, repr=False
    )
    _settlements_at: dict[tuple[int, int], tuple[DelistingExit, ...]] = dataclasses.field(
        init=False, repr=False
    )
    _exits_of: dict[int, tuple[DelistingExit, ...]] = dataclasses.field(init=False, repr=False)
    _windows: dict[tuple[str, str], MinuteWindow] = dataclasses.field(init=False, repr=False)
    _exit_fill_times: dict[tuple[str, str], pd.Timestamp] = dataclasses.field(
        init=False, repr=False
    )
    _termination_index: dict[int, int] = dataclasses.field(init=False, repr=False)
    _unobserved: dict[int, tuple[tuple[pd.Timestamp, pd.Timestamp, pd.Timestamp], ...]] = (
        dataclasses.field(init=False, repr=False)
    )
    _unobserved_symbols: frozenset[str] = dataclasses.field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._check_grid()
        self._check_bars()
        self._index_funding()
        self._index_minutes_and_exits()
        self._index_terminations()
        self._index_unobserved()

    # -- construction ------------------------------------------------------------------------------

    def _set(self, name: str, value: object) -> None:
        object.__setattr__(self, name, value)

    def _check_grid(self) -> None:
        hours = self.hours
        if not isinstance(hours, pd.DatetimeIndex):
            raise TypeError("MarketData.hours must be a pandas DatetimeIndex")
        if hours.tz is None or str(hours.tz) != "UTC":
            raise ValueError(f"MarketData.hours must be tz-aware UTC, got tz={hours.tz}")
        if hours.unit != "us":
            raise ValueError(f"MarketData.hours must have microsecond unit, got {hours.unit}")
        if len(hours) == 0:
            raise ValueError("MarketData.hours is empty")
        if (hours != hours.floor("h")).any():
            raise ValueError("MarketData.hours must sit on whole hours")
        if len(hours) > 1 and not (np.diff(hours.asi8) == _HOUR.value // 1000).all():
            raise ValueError("MarketData.hours must be contiguous and hourly")
        symbols = tuple(self.symbols)
        if not symbols or not all(isinstance(s, str) and s for s in symbols):
            raise ValueError("MarketData.symbols must be non-empty strings")
        if len(set(symbols)) != len(symbols):
            raise ValueError("MarketData.symbols has duplicates")
        self._set("symbols", symbols)
        self._set("_symbol_index", {s: i for i, s in enumerate(symbols)})

    def _check_bars(self) -> None:
        shape = (len(self.hours), len(self.symbols))
        for name in ("open", "high", "low", "close", "quote_volume"):
            values = np.asarray(getattr(self, name), dtype=np.float64)
            if values.shape != shape:
                raise ValueError(f"MarketData.{name} has shape {values.shape}, expected {shape}")
            self._set(name, _readonly(values))
        traded = np.asarray(self.traded)
        if traded.dtype != np.bool_ or traded.shape != shape:
            raise ValueError(f"MarketData.traded must be a bool array of shape {shape}")
        self._set("traded", _readonly(traded))
        o, h, lo, c = self.open, self.high, self.low, self.close
        with np.errstate(invalid="ignore"):
            real = (
                np.isfinite(o)
                & np.isfinite(h)
                & np.isfinite(lo)
                & np.isfinite(c)
                & (lo > 0)
                & (lo <= o)
                & (lo <= c)
                & (o <= h)
                & (c <= h)
            )
            negative_volume = self.quote_volume < 0
        bad = traded & ~real
        if bad.any():
            k, s = (int(i[0]) for i in np.nonzero(bad))
            raise ValueError(
                f"{bad.sum()} traded bars are not real bars (finite, positive, low <= open/close "
                f"<= high), first {self.symbols[s]} at {self.hours[k]}"
            )
        if negative_volume.any():
            raise ValueError("MarketData.quote_volume has negative values")

    def _index_funding(self) -> None:
        hour = np.asarray(self.funding_hour)
        symbol = np.asarray(self.funding_symbol)
        rate = np.asarray(self.funding_rate, dtype=np.float64)
        mark = np.asarray(self.funding_mark, dtype=np.float64)
        n = hour.shape[0] if hour.ndim == 1 else -1
        if any(a.ndim != 1 or a.shape[0] != n for a in (hour, symbol, rate, mark)):
            raise ValueError("the funding arrays must be one-dimensional and of equal length")
        if n and (hour.dtype.kind not in "iu" or symbol.dtype.kind not in "iu"):
            raise ValueError("funding_hour and funding_symbol must be integer indices")
        hour, symbol = hour.astype(np.int64), symbol.astype(np.int64)
        if n and not ((hour >= 0) & (hour < len(self.hours))).all():
            raise ValueError("a funding_hour is outside the hour grid")
        if n and not ((symbol >= 0) & (symbol < len(self.symbols))).all():
            raise ValueError("a funding_symbol is outside the symbols")
        if not np.isfinite(rate).all():
            raise ValueError("a funding rate is not finite")
        # A non-positive mark is not a usable mark: the documented contract already treats a
        # non-finite mark as unknown and makes the engine fall back to the hour price, then the
        # last traded close. Exchange feeds emit zero for a mark that was not published (for
        # example in the hours around a new listing), so coerce it to unknown rather than
        # refusing the whole store.
        with np.errstate(invalid="ignore"):
            mark = np.where(np.isfinite(mark) & (mark > 0), mark, np.nan)
        if n and len(set(zip(hour.tolist(), symbol.tolist(), strict=True))) != n:
            raise ValueError("two funding events share a symbol and an hour: each is charged once")
        rank = np.empty(len(self.symbols), dtype=np.int64)
        rank[np.argsort(np.asarray(self.symbols))] = np.arange(len(self.symbols))
        order = np.lexsort((np.arange(n), rank[symbol] if n else symbol, hour))
        for name, value in (
            ("funding_hour", hour),
            ("funding_symbol", symbol),
            ("funding_rate", rate),
            ("funding_mark", mark),
        ):
            self._set(name, _readonly(value))
        self._set("_funding_order", _readonly(order))
        self._set("_funding_sorted_hours", _readonly(hour[order]))

    def _hour_slot(self, t: pd.Timestamp) -> int | None:
        floor = t.floor("h")
        if floor < self.hours[0] or floor > self.hours[-1]:
            return None
        return int(self.hours.get_loc(floor))

    def _index_minutes_and_exits(self) -> None:
        windows: dict[tuple[str, str], MinuteWindow] = {}
        for window in self.minutes:
            if not isinstance(window, MinuteWindow):
                raise TypeError(f"MarketData.minutes holds a {type(window).__name__}")
            key = (window.notice_id, window.symbol)
            if key in windows:
                raise ValueError(f"two 1m windows for notice {key[0]} and symbol {key[1]}")
            windows[key] = window
        exits_at: dict[tuple[int, int], list[DelistingExit]] = {}
        settlements_at: dict[tuple[int, int], list[DelistingExit]] = {}
        exits_of: dict[int, list[DelistingExit]] = {}
        fill_times: dict[tuple[str, str], pd.Timestamp] = {}
        seen: set[tuple[str, str]] = set()
        for exit_ in self.exits:
            if not isinstance(exit_, DelistingExit):
                raise TypeError(f"MarketData.exits holds a {type(exit_).__name__}")
            si = self.symbol_index(exit_.symbol)
            key = (exit_.notice_id, exit_.symbol)
            if key in seen:
                raise ValueError(f"two exits for notice {key[0]} and symbol {key[1]}")
            seen.add(key)
            window = windows.get(key)
            if exit_.exit_price is not None:
                if window is None:
                    raise ValueError(
                        f"{key[0]} {key[1]}: an exit price comes from the 1m bars, but there is "
                        "no 1m window"
                    )
                fill_times[key] = self._check_exit_price(exit_, window)
            exits_of.setdefault(si, []).append(exit_)
            slot = self._hour_slot(exit_.exit_time)
            if slot is not None:
                exits_at.setdefault((si, slot), []).append(exit_)
            if exit_.settlement_at is not None:
                slot = self._hour_slot(exit_.settlement_at)
                if slot is not None:
                    settlements_at.setdefault((si, slot), []).append(exit_)

        def ordered(group: list[DelistingExit], field: str) -> tuple[DelistingExit, ...]:
            return tuple(sorted(group, key=lambda e: (getattr(e, field), e.notice_id)))

        self._set("_windows", windows)
        self._set("_exit_fill_times", fill_times)
        self._set("_exits_at", {k: ordered(v, "exit_time") for k, v in exits_at.items()})
        self._set(
            "_settlements_at", {k: ordered(v, "settlement_at") for k, v in settlements_at.items()}
        )
        self._set("_exits_of", {k: ordered(v, "exit_time") for k, v in exits_of.items()})
        self._set("exits", tuple(self.exits))
        self._set("minutes", tuple(self.minutes))

    @staticmethod
    def _check_exit_price(exit_: DelistingExit, window: MinuteWindow) -> pd.Timestamp:
        """The exit price must be the open of the first traded 1m bar at or after ``exit_time``;
        returns that bar's open time."""

        start = int(np.searchsorted(window.open_time, _to_datetime64(exit_.exit_time), "left"))
        for i in range(start, window.open_time.size):
            if window.trades[i] > 0:
                if float(window.open[i]) != exit_.exit_price:
                    raise ValueError(
                        f"{exit_.notice_id} {exit_.symbol}: exit price {exit_.exit_price!r} is not "
                        f"{float(window.open[i])!r}, the open of the first traded 1m bar at or "
                        f"after {exit_.exit_time}"
                    )
                return pd.Timestamp(window.open_time[i]).tz_localize("UTC")
        raise ValueError(
            f"{exit_.notice_id} {exit_.symbol}: exit price {exit_.exit_price!r} but no traded 1m "
            f"bar at or after {exit_.exit_time} in its window"
        )

    def _index_terminations(self) -> None:
        index: dict[int, int] = {}
        clean: dict[str, pd.Timestamp] = {}
        for symbol, when in self.terminations.items():
            si = self.symbol_index(symbol)
            when = aware_utc(when, f"termination of {symbol}")
            if when != when.floor("h"):
                raise ValueError(f"the termination of {symbol} ({when}) is not a whole hour")
            clean[symbol] = when
            slot = self._hour_slot(when)
            if slot is not None:
                index[si] = slot
        self._set("terminations", types.MappingProxyType(clean))
        self._set("_termination_index", index)

    # -- lookups -----------------------------------------------------------------------------------

    def _index_unobserved(self) -> None:
        indexed = {}
        normalized = []
        for entry in self.unobserved:
            if not isinstance(entry, Mapping) or set(entry) != {
                "symbol",
                "start",
                "end",
                "active_end",
            }:
                raise ValueError("unobserved intervals need symbol/start/end/active_end")
            symbol = entry["symbol"]
            si = self.symbol_index(symbol)
            start, end, active = (
                aware_utc(pd.Timestamp(entry[key]), key) for key in ("start", "end", "active_end")
            )
            if start != start.floor("h") or end != active.ceil("h") or not start < active <= end:
                raise ValueError("unobserved intervals need an increasing, whole-hour mask")
            lo, hi = (int(self.hours.searchsorted(bound, side="left")) for bound in (start, end))
            if self.traded[lo:hi, si].any() or any(
                not np.isnan(getattr(self, field)[lo:hi, si]).all()
                for field in ("open", "high", "low", "close", "quote_volume")
            ):
                raise ValueError(
                    "an unobserved interval contains supplied price or volume observations"
                )
            for window in self.minutes:
                if window.symbol != symbol:
                    continue
                inside = (window.open_time >= _to_datetime64(start)) & (
                    window.open_time < _to_datetime64(active)
                )
                if any(
                    np.isfinite(getattr(window, field)[inside]).any()
                    for field in ("open", "high", "low", "trades")
                ):
                    raise ValueError("an unobserved interval contains supplied minute observations")
            indexed.setdefault(si, []).append((start, end, active))
            normalized.append(
                types.MappingProxyType(
                    dict(
                        symbol=symbol,
                        start=start,
                        end=end,
                        active_end=active,
                    )
                )
            )
        for si, spans in indexed.items():
            spans.sort()
            if any(left[1] > right[0] for left, right in zip(spans, spans[1:])):
                raise ValueError("unobserved intervals overlap for a symbol")
            indexed[si] = tuple(spans)
        self._set("_unobserved", indexed)
        self._set("_unobserved_symbols", frozenset(entry["symbol"] for entry in normalized))
        self._set("unobserved", tuple(normalized))

    def require_observed(
        self, si: int, start: pd.Timestamp, end: pd.Timestamp, dependency: str, *, minutes=False
    ) -> None:
        """Reject an actual price/volume dependency; never manufacture an observation."""
        if end == start:
            return
        if end < start:
            raise ValueError("a price/volume dependency range cannot run backwards")
        for first, stop, active in self._unobserved.get(si, ()):
            boundary = active if minutes else stop
            if start < boundary and first < end:
                from .unobserved import UnobservedTradeDataError

                evidence = dict(
                    schema="top40-v9-unobserved-execution-dependency-v1",
                    symbol=self.symbols[si],
                    dependency=dependency,
                    requested_start=start.isoformat(),
                    requested_end=end.isoformat(),
                    unknown_start=first.isoformat(),
                    unknown_end=stop.isoformat(),
                    active_end=active.isoformat(),
                )
                error = UnobservedTradeDataError(
                    f"unobserved trade data required by {dependency} for {self.symbols[si]} "
                    f"during {start.isoformat()}..{end.isoformat()}"
                )
                error.evidence = evidence
                raise error

    def require_hour(self, k: int, si: int, dependency: str) -> None:
        if si in self._unobserved and 0 <= k < len(self.hours):
            self.require_observed(si, self.hours[k], self.hours[k] + _HOUR, dependency)

    def hour_index(self, t: pd.Timestamp) -> int:
        """The index of hour ``t``; ``KeyError`` when ``t`` is not an hour of this market."""

        t = aware_utc(t, "hour")
        try:
            return int(self.hours.get_loc(t))
        except KeyError:
            raise KeyError(
                f"{t} is not an hour of this market ({self.hours[0]} .. {self.hours[-1]})"
            ) from None

    def symbol_index(self, s: str) -> int:
        """The column of symbol ``s``; ``KeyError`` when the market does not carry it."""

        try:
            return self._symbol_index[s]
        except KeyError:
            raise KeyError(f"{s!r} is not a symbol of this market") from None

    def last_traded_close(self, k: int, si: int) -> float | None:
        """The close of the last traded bar at or before hour ``k`` (``None`` if there is none)."""

        traded = self.traded
        while k >= 0:
            self.require_hour(k, si, "last_traded_close")
            if traded[k, si]:
                return float(self.close[k, si])
            k -= 1
        return None

    def funding_at(self, k: int) -> np.ndarray:
        """Indices of the funding events of hour ``k``, ordered by symbol name."""

        lo = int(np.searchsorted(self._funding_sorted_hours, k, "left"))
        hi = int(np.searchsorted(self._funding_sorted_hours, k, "right"))
        return self._funding_order[lo:hi]

    def exits_at(self, si: int, k: int) -> tuple[DelistingExit, ...]:
        """Exits of symbol ``si`` whose ``exit_time`` falls in hour ``k``, in time order."""

        return self._exits_at.get((si, k), ())

    def settlements_at(self, si: int, k: int) -> tuple[DelistingExit, ...]:
        """Exits of symbol ``si`` whose ``settlement_at`` falls in hour ``k``, in time order."""

        return self._settlements_at.get((si, k), ())

    def exits_of(self, si: int) -> tuple[DelistingExit, ...]:
        """Every exit of symbol ``si``, in time order."""

        return self._exits_of.get(si, ())

    def window(self, exit_: DelistingExit) -> MinuteWindow | None:
        """The 1m bars of ``exit_``'s notice, if any."""

        return self._windows.get((exit_.notice_id, exit_.symbol))

    def exit_fill_time(self, exit_: DelistingExit) -> pd.Timestamp:
        """When ``exit_`` fills: the open time of its exit-price 1m bar, else its ``exit_time``."""

        return self._exit_fill_times.get((exit_.notice_id, exit_.symbol), exit_.exit_time)

    def termination_index(self, si: int) -> int | None:
        """The hour index of symbol ``si``'s no-notice termination, if it falls on this grid."""

        return self._termination_index.get(si)
