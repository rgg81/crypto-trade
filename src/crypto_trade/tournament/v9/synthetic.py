"""Synthetic Top-40 V8 data for tests: canonical frames, a frozen generation and an IS mount.

Built by Task 12 and shared by the framework tasks (15, 16, 19, 20, 22, 34, 37). Use::

    from crypto_trade.tournament.v9.synthetic import make_fixture_mount, make_fixture_store

    gen = make_fixture_store(tmp_path)                      # data/top40v9/gen/<id> under tmp_path
    mount = make_fixture_mount(gen, "2021-06-07")           # mounts/is-<id> beside it
    store = CausalStore.open(gen)

The data is small but carries, in miniature, every shape the framework has to survive:

- ``BTCUSDT`` and ``ETHUSDT`` (the benchmarks) plus generated alts. The alts' names are random, so
  alphabetical order is not volume order: code that sorts by name instead of by rank shows.
- Trending symbols (a persistent drift) and mean-reverting ones (an Ornstein-Uhlenbeck log price),
  as 1h bars with consistent OHLC (``low <= open, close <= high``).
- Funding every 8 h with millisecond jitter (``08:00:00.005``); one symbol switches to 4 h; an event
  inside a trading halt has no mark.
- Hourly open interest from three days after the start (from its first bar for a late listing),
  with blank buckets (NaN, ``n_obs == 0``) and ``available_time = hour + 1 h + lag``.
- A weekly universe: the top ``POLICY.universe.size`` by the median daily quote volume of the
  trailing 7 days, among symbols with 95 % of their hours traded and no pending delisting. The
  start Monday has no history, so it has no members.
- One delisting notice with its 1m window and exit quote: announced on a Wednesday at 10:26:13,
  so the exit time is 10:31:13; the 10:32 minute never traded, so the exit fills at the 10:33 open.
  Bars stop at the settlement.
- One no-notice termination, two late listings, one 5-hour halt (missing bars, covering the 08:00
  funding hour) and one zero-volume placeholder bar.

``fixture_facts`` names every special symbol and time, so a test can find them without searching.
Specials need enough symbols: the delisting needs 3, the termination 4, the late listings 6, the
halt 7, the placeholder 8 and the funding switch 9 (the default 45 has them all).

Building is cached per parameter set: the canonical frames in memory and the generation in a
temporary directory; ``make_fixture_store`` copies the cached generation into ``tmp_path``, so a
test may tamper with its copy freely.
"""

from __future__ import annotations

import atexit
import dataclasses
import functools
import hashlib
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.snapshot import (
    MOUNT_PREFIX,
    build_generation,
    build_is_mount,
)
from crypto_trade.tournament.v9.windows import assert_monday, utc

HOUR_US = 3_600_000_000
MINUTE_US = 60_000_000
DAY_US = 24 * HOUR_US
WEEK_US = 7 * DAY_US
BENCHMARK_SYMBOLS = ("BTCUSDT", "ETHUSDT")
CANONICAL_NAMES = (
    "bars_1h",
    "funding",
    "open_interest_1h",
    "klines_1m_events",
    "contracts",
    "notices",
    "membership",
    "exits",
    "terminations",
)


class ReadOnlyMap(Mapping):
    """A read-only mapping for cached facts: no item can be set, and a deep copy (as in
    ``dataclasses.asdict``) is the object itself, which a ``MappingProxyType`` cannot do."""

    __slots__ = ("_items",)

    def __init__(self, items: Mapping) -> None:
        object.__setattr__(self, "_items", dict(items))

    def __getitem__(self, key):
        return self._items[key]

    def __iter__(self) -> Iterator:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:
        return f"ReadOnlyMap({self._items!r})"

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("a ReadOnlyMap cannot change")

    def __copy__(self) -> ReadOnlyMap:
        return self

    def __deepcopy__(self, memo: dict) -> ReadOnlyMap:
        return self

    def __reduce__(self) -> tuple:
        return (ReadOnlyMap, (self._items,))


@dataclasses.dataclass(frozen=True)
class FixtureFacts:
    """Where the fixture put its special cases. Times are UTC; ``None`` when ``n_symbols`` is too
    small for that case."""

    start: pd.Timestamp
    end: pd.Timestamp  # exclusive; the generation's end
    symbols: tuple[str, ...]  # sorted, as in the generation
    by_volume: tuple[str, ...]  # index order: 0 is the largest
    trending: frozenset[str]
    mean_reverting: frozenset[str]
    member_weeks: tuple[pd.Timestamp, ...]  # Mondays that have members
    delisted: str | None
    notice_id: str | None
    announced_at: pd.Timestamp | None
    settlement_at: pd.Timestamp | None
    exit_time: pd.Timestamp | None
    exit_fill_minute: pd.Timestamp | None  # the first traded 1m bar at or after exit_time
    exit_price: float | None
    zero_trade_minute: pd.Timestamp | None
    terminated: str | None
    last_real_bar: pd.Timestamp | None
    listings: Mapping[str, pd.Timestamp]  # late listing -> its first bar (read-only)
    halt: tuple[str, pd.Timestamp, pd.Timestamp] | None  # symbol, first missing hour, first back
    placeholder: tuple[str, pd.Timestamp] | None  # symbol, zero-volume hour
    funding_switch: tuple[str, pd.Timestamp] | None  # symbol, first 4h-interval event hour


def _ts(us: int) -> pd.Timestamp:
    return pd.Timestamp(int(us), unit="us", tz="UTC")


def _times(us: np.ndarray) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(np.asarray(us, dtype=np.int64).view("datetime64[us]")).tz_localize(
        "UTC"
    )


def _strings(values) -> pd.api.extensions.ExtensionArray:
    return pd.array(list(values), dtype="str")


def _names(rng: np.random.Generator, count: int) -> list[str]:
    letters = np.array(list("ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
    names = list(BENCHMARK_SYMBOLS[:count])
    seen = {name[:-4] for name in names}
    while len(names) < count:
        base = "".join(rng.choice(letters, size=int(rng.integers(3, 6))))
        if base in seen:
            continue
        seen.add(base)
        names.append(f"{base}USDT")
    return names


def _week_time(t0: int, weeks: int, fraction: float, offset_us: int) -> int:
    """A time ``offset_us`` into the week at ``fraction`` of the timeline (never the first week,
    never past the last)."""

    week = min(weeks - 1, max(1, int(round(fraction * weeks))))
    return t0 + week * WEEK_US + offset_us


@functools.lru_cache(maxsize=8)
def _build(
    n_symbols: int, weeks: int, start: str, seed: int
) -> tuple[dict[str, pd.DataFrame], FixtureFacts]:
    if n_symbols < 2:
        raise ValueError("the fixture needs at least the two benchmarks, BTCUSDT and ETHUSDT")
    if weeks < 2:
        raise ValueError("the fixture needs at least two weeks: the first one has no members")
    t_start = utc(start)
    assert_monday(t_start)
    rng = np.random.default_rng(seed)
    t0 = t_start.value // 1000
    S, H = n_symbols, weeks * 168  # noqa: N806 (panel dimensions)
    hours = t0 + np.arange(H, dtype=np.int64) * HOUR_US
    names = _names(rng, S)

    # -- price paths ---------------------------------------------------------------------------
    trending = np.ones(S, dtype=bool)
    trending[2:] = np.arange(2, S) % 2 == 0
    sigma = np.concatenate([[0.006, 0.008], rng.uniform(0.008, 0.02, max(0, S - 2))])[:S]
    monthly = rng.uniform(0.05, 0.40, S) * np.where(rng.random(S) < 0.5, -1.0, 1.0)
    monthly[:2] = (0.15, 0.20)[:S]
    drift = np.where(trending, monthly / (30 * 24), 0.0)
    theta = np.where(trending, 0.0, 1.0 / (24.0 * rng.uniform(2.0, 6.0, S)))
    first_price = np.exp(rng.uniform(np.log(0.05), np.log(200.0), S))
    first_price[:2] = (30_000.0, 1_200.0)[:S]
    level = np.log(first_price)
    shocks = rng.standard_normal((H, S)) * sigma
    path = np.empty((H + 1, S))
    path[0] = level
    for k in range(H):
        path[k + 1] = path[k] + drift + shocks[k] - theta * (path[k] - level)
    opens, closes = np.exp(path[:-1]), np.exp(path[1:])
    wicks = np.abs(rng.standard_normal((2, H, S))) * sigma * 0.5
    highs = np.maximum(opens, closes) * np.exp(wicks[0])
    lows = np.minimum(opens, closes) * np.exp(-wicks[1])

    # -- volume: a slow popularity walk per symbol, so ranks near the cut-off churn ---------------
    scale = np.concatenate([[4e9, 2e9], 1.5e9 * 0.86 ** np.arange(max(0, S - 2))])[:S]
    scale = scale * np.concatenate([[1.0, 1.0], rng.uniform(0.85, 1.15, max(0, S - 2))])[:S]
    days = H // 24
    popularity = np.exp(np.cumsum(rng.normal(0.0, 0.06, (days, S)), axis=0))
    hour_of_day = np.arange(H) % 24
    intraday = 1.0 + 0.3 * np.sin(2.0 * np.pi * (hour_of_day - 14) / 24.0)
    activity = 0.5 + np.abs(shocks) / sigma
    quote_volume = (
        scale / 24.0 * np.repeat(popularity, 24, axis=0) * intraday[:, None] * activity
    ) * np.exp(rng.normal(0.0, 0.35, (H, S)))
    volume = quote_volume / ((opens + closes) / 2.0)
    taker_share = rng.uniform(0.42, 0.58, (H, S))
    trade_size = rng.uniform(300.0, 3_000.0, S)
    trades = np.maximum(1, np.rint(quote_volume / trade_size)).astype(np.int64)
    exists = np.ones((H, S), dtype=bool)

    # -- special cases -------------------------------------------------------------------------
    def k_of(us: int) -> int:
        return int((us - t0) // HOUR_US)

    facts: dict[str, object] = {
        "delisted": None,
        "notice_id": None,
        "announced_at": None,
        "settlement_at": None,
        "exit_time": None,
        "exit_fill_minute": None,
        "exit_price": None,
        "zero_trade_minute": None,
        "terminated": None,
        "last_real_bar": None,
        "halt": None,
        "placeholder": None,
        "funding_switch": None,
    }
    listings: dict[str, pd.Timestamp] = {}
    announced = settlement = None
    if S >= 3:  # delisting of the third-largest symbol
        announced = _week_time(t0, weeks, 0.55, 2 * DAY_US + 10 * HOUR_US + 26 * 60_000_000)
        announced += 13_000_000  # Wednesday 10:26:13
        settlement = (announced // DAY_US) * DAY_US + 5 * DAY_US + 9 * HOUR_US  # Monday 09:00
        exists[k_of(settlement) :, 2] = False
    if S >= 4:  # no-notice termination: the last real bar is a Thursday 14:00
        last = _week_time(t0, weeks, 0.7, 3 * DAY_US + 14 * HOUR_US)
        exists[k_of(last) + 1 :, 3] = False
        facts.update(terminated=names[3], last_real_bar=_ts(last))
    # Late listings: a Thursday 08:00 and a Tuesday 16:00.
    for index, fraction, offset in (
        (4, 0.25, 3 * DAY_US + 8 * HOUR_US),
        (5, 0.45, DAY_US + 16 * HOUR_US),
    ):
        if S > index:
            first = _week_time(t0, weeks, fraction, offset)
            exists[: k_of(first), index] = False
            listings[names[index]] = _ts(first)
    if S >= 7:  # a 5-hour halt, 06:00-11:00, over the 08:00 funding hour
        halt = _week_time(t0, weeks, 0.35, 2 * DAY_US + 6 * HOUR_US)
        exists[k_of(halt) : k_of(halt) + 5, 6] = False
        facts["halt"] = (names[6], _ts(halt), _ts(halt + 5 * HOUR_US))
    if S >= 8:  # a zero-volume placeholder bar: flat at the previous close
        k = k_of(_week_time(t0, weeks, 0.4, 4 * DAY_US + 3 * HOUR_US))
        flat = closes[k - 1, 7]
        opens[k, 7] = highs[k, 7] = lows[k, 7] = closes[k, 7] = flat
        quote_volume[k, 7] = volume[k, 7] = 0.0
        trades[k, 7] = 0
        facts["placeholder"] = (names[7], _ts(hours[k]))
    switch = None
    if S >= 9:  # funding switches from 8h to 4h on a Wednesday at 00:00
        switch = _week_time(t0, weeks, 0.6, 2 * DAY_US)
        facts["funding_switch"] = (names[8], _ts(switch + 4 * HOUR_US))
    taker_quote = quote_volume * taker_share
    taker_base = volume * taker_share
    traded = exists & (volume > 0)

    # -- bars_1h -------------------------------------------------------------------------------
    by_name = sorted(range(S), key=lambda i: names[i])
    sym = np.repeat(np.array(by_name), H)
    kk = np.tile(np.arange(H), S)
    keep = exists[kk, sym]
    sym, kk = sym[keep], kk[keep]
    names_arr = np.array(names)
    bars = pd.DataFrame(
        {
            "open_time": _times(hours[kk]),
            "symbol": _strings(names_arr[sym]),
            "open": opens[kk, sym],
            "high": highs[kk, sym],
            "low": lows[kk, sym],
            "close": closes[kk, sym],
            "volume": volume[kk, sym],
            "quote_volume": quote_volume[kk, sym],
            "trades": trades[kk, sym],
            "taker_buy_volume": taker_base[kk, sym],
            "taker_buy_quote_volume": taker_quote[kk, sym],
            "source": _strings(["archive"] * len(kk)),
        }
    )

    # -- notice, 1m window, exit -----------------------------------------------------------------
    notices_rows: list[dict[str, object]] = []
    minutes = None
    exits_rows: list[dict[str, object]] = []
    if announced is not None:
        symbol = names[2]
        notice_id = hashlib.sha256(f"fixture-notice-{seed}-{symbol}".encode()).hexdigest()[:32]
        title = f"Binance Futures Will Delist USDS-M {symbol} Perpetual Contract"
        notices_rows.append(
            {
                "notice_id": notice_id,
                "symbol": symbol,
                "kind": "delisting",
                "announced_at": _ts(announced),
                "settlement_at": _ts(settlement),
                "source": "cms",
                "title": title,
                "url": f"https://www.binance.com/en/support/announcement/{notice_id}",
                "raw_sha256": hashlib.sha256(title.encode()).hexdigest(),
            }
        )
        window_start = (announced // HOUR_US) * HOUR_US
        minutes, fill_us, zero_us = _minute_window(
            rng,
            notice_id,
            symbol,
            window_start,
            exit_us=announced + POLICY.lifecycle.delisting_latency_minutes * MINUTE_US,
            bars=(opens[:, 2], highs[:, 2], lows[:, 2], closes[:, 2], volume[:, 2], trades[:, 2]),
            k0=k_of(window_start),
        )
        exit_us = announced + POLICY.lifecycle.delisting_latency_minutes * MINUTE_US
        price = float(minutes.loc[minutes["open_time"] == _ts(fill_us), "open"].iloc[0])
        exits_rows.append(
            {"notice_id": notice_id, "symbol": symbol, "exit_time": _ts(exit_us), "price": price}
        )
        facts.update(
            delisted=symbol,
            notice_id=notice_id,
            announced_at=_ts(announced),
            settlement_at=_ts(settlement),
            exit_time=_ts(exit_us),
            exit_fill_minute=_ts(fill_us),
            exit_price=price,
            zero_trade_minute=_ts(zero_us),
        )
    if minutes is None:
        minutes = _empty_minutes()

    # -- funding ---------------------------------------------------------------------------------
    life_first = np.array([hours[exists[:, s]].min() for s in range(S)])
    life_last = np.array([hours[exists[:, s]].max() for s in range(S)])
    bias = np.where(trending, np.sign(drift) * 1e-4, 3e-5)
    bias[:2] = 1e-4
    funding_parts = []
    for s in by_name:
        due = (hours % (8 * HOUR_US) == 0) & (hours >= life_first[s]) & (hours <= life_last[s])
        if switch is not None and s == 8:
            due |= (hours % (4 * HOUR_US) == 0) & (hours >= switch) & (hours <= life_last[s])
        k = np.flatnonzero(due)
        jitter = rng.choice(np.array([0, 1_000, 5_000]), size=k.size, p=[0.6, 0.2, 0.2])
        jitter[:1] = 0
        when = hours[k] + jitter
        interval = np.diff(hours[k], prepend=hours[k][0] - 8 * HOUR_US) / HOUR_US
        mark = np.where(exists[k, s], opens[k, s] * (1.0 + rng.normal(0.0, 2e-4, k.size)), np.nan)
        funding_parts.append(
            pd.DataFrame(
                {
                    "funding_time": _times(when),
                    "hour": _times(hours[k]),
                    "symbol": _strings([names[s]] * k.size),
                    "rate": bias[s] + rng.normal(0.0, 6e-5, k.size),
                    "mark_price": mark,
                    "interval_hours": interval.astype(np.float64),
                    "source": _strings(["archive"] * k.size),
                }
            )
        )
    funding = pd.concat(funding_parts, ignore_index=True)

    # -- open interest -------------------------------------------------------------------------
    lag_us = POLICY.lifecycle.oi_available_lag_minutes * MINUTE_US
    contracts0 = scale / first_price * 0.05
    oi_walk = contracts0 * np.exp(np.cumsum(rng.normal(0.0, 0.004, (H, S)), axis=0))
    blank = rng.random((H, S)) < 0.004
    partial = rng.random((H, S)) < 0.01
    oi_parts = []
    for s in by_name:
        k = np.flatnonzero(exists[:, s] & (hours >= t0 + 3 * DAY_US))
        if names[s] in listings:
            k = np.flatnonzero(exists[:, s])
        oi = np.where(blank[k, s], np.nan, oi_walk[k, s])
        n_obs = np.where(blank[k, s], 0, np.where(partial[k, s], 11, 12)).astype(np.int64)
        oi_parts.append(
            pd.DataFrame(
                {
                    "hour": _times(hours[k]),
                    "symbol": _strings([names[s]] * k.size),
                    "oi": oi,
                    "oi_value": oi * closes[k, s],
                    "n_obs": n_obs,
                    "available_time": _times(hours[k] + HOUR_US + lag_us),
                }
            )
        )
    open_interest = pd.concat(oi_parts, ignore_index=True)

    # -- weekly universe ---------------------------------------------------------------------------
    daily_quote = np.where(exists, quote_volume, 0.0).reshape(days, 24, S).sum(axis=1)
    daily_traded = traded.reshape(days, 24, S).sum(axis=1)
    needed = int(np.ceil(POLICY.universe.minimum_completeness * 168))
    member_rows: list[dict[str, object]] = []
    member_weeks: list[pd.Timestamp] = []
    for w in range(1, weeks):
        monday = t0 + w * WEEK_US
        window = slice(7 * (w - 1), 7 * w)
        complete = daily_traded[window].sum(axis=0) >= needed
        pending = np.zeros(S, dtype=bool)
        if announced is not None and announced < monday < settlement:
            pending[2] = True
        median = np.median(daily_quote[window], axis=0)
        eligible = [s for s in range(S) if complete[s] and not pending[s]]
        ranked = sorted(eligible, key=lambda s: (-median[s], names[s]))[: POLICY.universe.size]
        if ranked:
            member_weeks.append(_ts(monday))
        for rank, s in enumerate(ranked, start=1):
            member_rows.append(
                {
                    "week": _ts(monday),
                    "symbol": names[s],
                    "rank": rank,
                    "median_quote_volume": float(median[s]),
                }
            )
    membership = _frame(
        member_rows, {"week": "ts", "symbol": "str", "rank": "i8", "median_quote_volume": "f8"}
    )

    # -- contracts, notices, exits, terminations -------------------------------------------------
    last_real = np.array([hours[traded[:, s]].max() for s in range(S)])
    archive_only = {facts["delisted"], facts["terminated"]} - {None}
    contracts = pd.DataFrame(
        {
            "symbol": _strings(names_arr[by_name]),
            "base": _strings([names[s][:-4] for s in by_name]),
            "onboard_time": _times(life_first[by_name]),
            "first_bar": _times(life_first[by_name]),
            "last_real_bar": _times(last_real[by_name]),
            "eligible": np.ones(S, dtype=bool),
            "reasons": _strings([""] * S),
            "archive_only": np.array([names[s] in archive_only for s in by_name], dtype=bool),
        }
    )
    notices = _frame(
        notices_rows,
        {
            "notice_id": "str",
            "symbol": "str",
            "kind": "str",
            "announced_at": "ts",
            "settlement_at": "ts",
            "source": "str",
            "title": "str",
            "url": "str",
            "raw_sha256": "str",
        },
    )
    exits = _frame(
        exits_rows, {"notice_id": "str", "symbol": "str", "exit_time": "ts", "price": "f8"}
    )
    termination_rows = []
    if facts["terminated"] is not None:
        termination_rows.append(
            {"symbol": facts["terminated"], "last_real_bar": facts["last_real_bar"]}
        )
    terminations = _frame(termination_rows, {"symbol": "str", "last_real_bar": "ts"})

    frames = {
        "bars_1h": bars,
        "funding": funding,
        "open_interest_1h": open_interest,
        "klines_1m_events": minutes,
        "contracts": contracts,
        "notices": notices,
        "membership": membership,
        "exits": exits,
        "terminations": terminations,
    }
    result = FixtureFacts(
        start=t_start,
        end=_ts(t0 + weeks * WEEK_US),
        symbols=tuple(sorted(names)),
        by_volume=tuple(names),
        trending=frozenset(names[s] for s in range(S) if trending[s]),
        mean_reverting=frozenset(names[s] for s in range(S) if not trending[s]),
        member_weeks=tuple(member_weeks),
        listings=ReadOnlyMap(listings),  # the facts are cached: never mutable
        **facts,
    )
    return frames, result


def _frame(rows: list[dict[str, object]], columns: dict[str, str]) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=list(columns))
    for column, kind in columns.items():
        if kind == "str":
            frame[column] = frame[column].astype("str")
        elif kind == "ts":
            index = pd.DatetimeIndex(frame[column]).as_unit("us")
            frame[column] = index.tz_localize("UTC") if index.tz is None else index
        elif kind == "i8":
            frame[column] = frame[column].astype(np.int64)
        else:
            frame[column] = frame[column].astype(np.float64)
    return frame


def _empty_minutes() -> pd.DataFrame:
    return _frame(
        [],
        {
            "notice_id": "str",
            "open_time": "ts",
            "symbol": "str",
            "open": "f8",
            "high": "f8",
            "low": "f8",
            "close": "f8",
            "volume": "f8",
        },
    ).assign(trades=np.zeros(0, dtype=np.int64))


def _minute_window(
    rng: np.random.Generator,
    notice_id: str,
    symbol: str,
    window_start: int,
    *,
    exit_us: int,
    bars: tuple[np.ndarray, ...],
    k0: int,
) -> tuple[pd.DataFrame, int, int]:
    """1440 one-minute bars inside the 24 hourly bars from ``window_start``: each hour's minutes
    open at the hour's open and stay inside its range. The first minute at or after ``exit_us``
    never traded (flat at the previous close), so the exit fills at the next minute's open.
    Returns the frame, the fill minute and the zero-trade minute (µs)."""

    opens, highs, lows, closes, volumes, trades = bars
    m_open, m_high, m_low, m_close, m_volume, m_trades = ([] for _ in range(6))
    for k in range(k0, k0 + 24):
        o, h, lo, c = opens[k], highs[k], lows[k], closes[k]
        steps = np.linspace(o, c, 61)[1:] + rng.normal(0.0, (h - lo) / 10.0, 60)
        close = np.clip(steps, lo, h)
        close[-1] = c
        open_ = np.concatenate([[o], close[:-1]])
        top = np.maximum(open_, close)
        bottom = np.minimum(open_, close)
        m_open.append(open_)
        m_close.append(close)
        m_high.append(np.minimum(h, top + np.abs(rng.normal(0.0, (h - lo) / 20.0, 60))))
        m_low.append(np.maximum(lo, bottom - np.abs(rng.normal(0.0, (h - lo) / 20.0, 60))))
        m_volume.append(volumes[k] / 60.0 * rng.uniform(0.5, 1.5, 60))
        m_trades.append(np.maximum(1, np.rint(trades[k] / 60.0 * rng.uniform(0.5, 1.5, 60))))
    times = window_start + np.arange(1440, dtype=np.int64) * MINUTE_US
    o, h, lo, c = (np.concatenate(x) for x in (m_open, m_high, m_low, m_close))
    volume = np.concatenate(m_volume)
    trades_out = np.concatenate(m_trades).astype(np.int64)
    zero = int(np.searchsorted(times, exit_us, side="left"))
    flat = c[zero - 1]
    o[zero] = h[zero] = lo[zero] = c[zero] = flat
    volume[zero] = 0.0
    trades_out[zero] = 0
    o[zero + 1] = flat  # the next minute opens where the market stood
    h[zero + 1] = max(h[zero + 1], flat)
    lo[zero + 1] = min(lo[zero + 1], flat)
    frame = pd.DataFrame(
        {
            "notice_id": _strings([notice_id] * times.size),
            "open_time": _times(times),
            "symbol": _strings([symbol] * times.size),
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "volume": volume,
            "trades": trades_out,
        }
    )
    return frame, int(times[zero + 1]), int(times[zero])


def fixture_frames(
    *, n_symbols: int = 45, weeks: int = 60, start: str = "2021-01-04", seed: int = 0
) -> dict[str, pd.DataFrame]:
    """The canonical frames (copies: mutate freely), each passing ``datasets.validate_frame``."""

    frames, _ = _build(n_symbols, weeks, start, seed)
    return {name: frame.copy() for name, frame in frames.items()}


def fixture_facts(
    *, n_symbols: int = 45, weeks: int = 60, start: str = "2021-01-04", seed: int = 0
) -> FixtureFacts:
    return _build(n_symbols, weeks, start, seed)[1]


def write_canonical(directory: Path, frames: Mapping[str, pd.DataFrame]) -> Path:
    """Write ``frames`` as a canonical directory (one ``<name>.parquet`` each) plus a receipt."""

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for name, frame in frames.items():
        frame.to_parquet(directory / f"{name}.parquet", index=False)
    (directory / "receipts").mkdir(exist_ok=True)
    (directory / "receipts" / "fixture.json").write_text(
        json.dumps({"builder": "tests/tournament/v9_fixtures.py"}, sort_keys=True) + "\n"
    )
    return directory


def write_fixture_canonical(
    directory: Path,
    *,
    n_symbols: int = 45,
    weeks: int = 60,
    start: str = "2021-01-04",
    seed: int = 0,
) -> Path:
    return write_canonical(
        directory, fixture_frames(n_symbols=n_symbols, weeks=weeks, start=start, seed=seed)
    )


_CACHE: list[Path] = []


def _cache_root() -> Path:
    if not _CACHE:
        root = Path(tempfile.mkdtemp(prefix="top40v9-synthetic-"))
        _CACHE.append(root)
        atexit.register(_remove_tree, root)
    return _CACHE[0]


def _remove_tree(root: Path) -> None:
    """``rmtree`` through the generation's 0555 directories."""

    if not root.exists():
        return
    for directory, _, _ in os.walk(root):
        os.chmod(directory, stat.S_IRWXU)
    shutil.rmtree(root, ignore_errors=True)


@functools.lru_cache(maxsize=8)
def _cached_generation(n_symbols: int, weeks: int, start: str, seed: int) -> Path:
    key = f"{n_symbols}-{weeks}-{start}-{seed}"
    root = _cache_root() / key
    canonical = write_fixture_canonical(
        root / "canonical", n_symbols=n_symbols, weeks=weeks, start=start, seed=seed
    )
    facts = fixture_facts(n_symbols=n_symbols, weeks=weeks, start=start, seed=seed)
    generation_id = build_generation(canonical, root / "gen", end=facts.end, start=facts.start)
    return root / "gen" / generation_id


def make_fixture_store(
    tmp_path: Path,
    *,
    n_symbols: int = 45,
    weeks: int = 60,
    start: str = "2021-01-04",
    seed: int = 0,
) -> Path:
    """A frozen generation under ``tmp_path/top40v9/gen/<generation_id>``; returns its root.

    The grid is ``[start, start + weeks)``. The generation is built once per parameter set and
    copied, so the copy belongs to the calling test alone (files 0444, directories 0555)."""

    cached = _cached_generation(n_symbols, weeks, str(start), seed)
    destination = Path(tmp_path) / "top40v9" / "gen" / cached.name
    if not destination.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(cached, destination)
    return destination


def make_fixture_mount(gen_root: Path, cut: str | pd.Timestamp) -> Path:
    """The IS mount of ``gen_root`` at ``cut``, beside it under ``../../mounts/is-<mount_id>``."""

    gen_root = Path(gen_root)
    out_root = gen_root.parent.parent / "mounts"
    mount_id = build_is_mount(gen_root, out_root, cut=utc(cut))
    return out_root / f"{MOUNT_PREFIX}{mount_id}"
