"""Simulation glue: the market a stage trades on, and the engine run at every cost (spec §4, §9;
plan Task 20).

Shared by the team kit and the official evaluator (ruling R-KIT-INTEGRITY), so it imports only
modules the kit ships, never ``official``.

``load_market`` builds the engine's ``MarketData`` from a frozen store's raw files (organizer-side
access: ``CausalStore.raw_array``/``raw_table``, never a strategy's). It slices the hours
``[start - 24h, end)``: the participation cap of the first hour reads the quote volume of the 24
hours before it, and a finite-cap ``simulate`` refuses a market without them. It carries, for the
symbols it is asked for and no others:

- the funding events inside those hours, each in its floor hour (funding times carry millisecond
  jitter);
- the delisting exits whose exit order goes in before ``end`` (``exit_time < end``), each with
  its notice's announcement and the settlement in force (``in_force_settlements``), and the 1m
  window of its notice and symbol;
- the no-notice terminations whose last real bar is one of those hours.

``evaluate_stream`` scores a book stream on one stage: the engine over the stage window, flat at
the policy's initial equity, at every policy cost multiplier, with ``metrics.summary`` (market and
BTC regime labels passed) for each. The stream may begin before the stage -- the official pass runs
continuously from the IS start -- but its decisions inside the window must be exactly the stage's
Mondays (ruling R-STAGE-MONDAYS), or nothing is scored.
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import metrics
from crypto_trade.tournament.v9.books import BookStream
from crypto_trade.tournament.v9.engine import EngineConfig, SimResult, WeekBook, simulate
from crypto_trade.tournament.v9.market import (
    DelistingExit,
    MarketData,
    MinuteWindow,
    aware_utc,
    floor_hour_index,
)
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.regimes import btc_regime_labels
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.unobserved import intervals_from_manifest
from crypto_trade.tournament.v9.windows import Stage, stage_bounds, stage_mondays

EVALUATED_STAGES = (Stage.IS, Stage.HOLDOUT, Stage.CATCHUP)
"""The stages a stream is scored on. The warm-up has no 24-hour prefix before its first hour, and
paper is open-ended: a desk drives the engine hour by hour instead."""

BAR_ARRAYS = ("open", "high", "low", "close", "quote_volume")

_HOUR = pd.Timedelta(hours=1)


# --------------------------------------------------------------------------------------------------
# the market


def load_market(
    store: CausalStore,
    start: pd.Timestamp,
    end: pd.Timestamp,
    symbols: Sequence[str],
    *,
    prefix_hours: int | None = None,
) -> MarketData:
    """The market of ``symbols`` over the hours ``[start - prefix, end)``.

    ``prefix_hours`` defaults to ``POLICY.costs.participation_lookback_hours`` (24): the hours the
    participation cap of ``start`` reads. The store must hold every one of those hours, and
    ``end`` may not pass its horizon. Every symbol must have a column in the store.
    """

    if not isinstance(store, CausalStore):
        raise TypeError(f"store must be a CausalStore, got {type(store).__name__}")
    start, end = _whole_hour(start, "start"), _whole_hour(end, "end")
    if end <= start:
        raise ValueError(f"end {end} is not after start {start}")
    names = _symbol_list(symbols)
    lookback = POLICY.costs.participation_lookback_hours if prefix_hours is None else prefix_hours
    if isinstance(lookback, bool) or not isinstance(lookback, numbers.Integral) or lookback < 0:
        raise ValueError(f"prefix_hours must be a non-negative number of hours, got {lookback!r}")
    first = start - pd.Timedelta(hours=int(lookback))
    grid = store.hours
    if first < store.start:
        raise ValueError(
            f"the market from {start} needs the {lookback} hours before it (from {first}) for "
            f"the participation cap, but the store starts at {store.start}"
        )
    if end > store.end:
        raise ValueError(f"end {end} is past the store's horizon {store.end}")
    lo = int(grid.get_loc(first))
    hi = len(grid) if end == store.end else int(grid.get_loc(end))
    hours = grid[lo:hi]

    column = {symbol: index for index, symbol in enumerate(store.symbols)}
    missing = [symbol for symbol in names if symbol not in column]
    if missing:
        raise KeyError(f"{missing} have no bars in this store")
    columns = [column[symbol] for symbol in names]
    bars = {
        field: np.array(store.raw_array(f"bars/{field}")[lo:hi, columns], dtype=np.float64)
        for field in BAR_ARRAYS
    }
    traded = np.array(store.raw_array("traded")[lo:hi, columns], dtype=np.bool_)

    position = {symbol: index for index, symbol in enumerate(names)}
    funding = _funding(store.raw_table("funding"), hours, position, first, end)
    exits, windows = _exits(store, position, end)
    return MarketData(
        hours=hours,
        symbols=tuple(names),
        open=bars["open"],
        high=bars["high"],
        low=bars["low"],
        close=bars["close"],
        quote_volume=bars["quote_volume"],
        traded=traded,
        funding_hour=funding[0],
        funding_symbol=funding[1],
        funding_rate=funding[2],
        funding_mark=funding[3],
        exits=exits,
        minutes=windows,
        terminations=_terminations(store.raw_table("terminations"), position, first, end),
        unobserved=tuple(
            entry
            for entry in intervals_from_manifest(store.manifest)
            if entry["symbol"] in position
        ),
    )


def in_force_settlements(
    notices: pd.DataFrame,
) -> dict[tuple[str, str], pd.Timestamp | None]:
    """The settlement time each ``(notice_id, symbol)`` acts on, or ``None``.

    A notice's settlement is in force unless a revision supersedes it: another notice of the same
    symbol announced after it and before that settlement, or at the same instant with a later or
    unknown settlement (``lifecycle.pending_at`` reads the revision in force the same way). A
    notice without a settlement time has none to act on. A notice announced after a settlement has
    passed (a relisted ticker named again) supersedes nothing.
    """

    by_symbol: dict[str, list[tuple[str, pd.Timestamp, pd.Timestamp | None]]] = {}
    for notice_id, symbol, announced, settlement in zip(
        notices["notice_id"],
        notices["symbol"],
        notices["announced_at"],
        notices["settlement_at"],
        strict=True,
    ):
        settles = None if pd.isna(settlement) else pd.Timestamp(settlement)
        by_symbol.setdefault(str(symbol), []).append(
            (str(notice_id), pd.Timestamp(announced), settles)
        )
    in_force: dict[tuple[str, str], pd.Timestamp | None] = {}
    for symbol, group in by_symbol.items():
        for notice_id, announced, settles in group:
            superseded = settles is not None and any(
                other_id != notice_id
                and (
                    announced < other_announced < settles
                    or (
                        other_announced == announced
                        and (other_settles is None or other_settles > settles)
                    )
                )
                for other_id, other_announced, other_settles in group
            )
            in_force[(notice_id, symbol)] = None if superseded else settles
    return in_force


def btc_regimes(store: CausalStore, end: pd.Timestamp) -> pd.Series | None:
    """The BTC regime label of every day before ``end`` (``regimes.btc_regime_labels``), from the
    store's BTC benchmark: each day's close is that of its last traded bar. ``None`` when the store
    holds no BTC close before ``end``."""

    end = _whole_hour(end, "end")
    hi = len(store.hours) if end >= store.end else int(store.hours.get_loc(end))
    column = list(store.symbols).index(store.benchmarks["BTC"])
    close = np.asarray(store.raw_array("bars/close")[:hi, column], dtype=np.float64)
    traded = np.asarray(store.raw_array("traded")[:hi, column], dtype=np.bool_)
    hourly = pd.Series(np.where(traded, close, np.nan), index=store.hours[:hi]).ffill()
    daily = hourly.resample("1D").last().dropna()
    if daily.empty:
        return None
    return btc_regime_labels(daily)


# --------------------------------------------------------------------------------------------------
# scoring a stream


def stage_weeks(
    stream: BookStream, stage: Stage, *, catchup_end: pd.Timestamp | None = None
) -> tuple[WeekBook, ...]:
    """The weeks of ``stream`` inside the stage window, which must be exactly the stage's Mondays
    (ruling R-STAGE-MONDAYS): a dropped, added or moved decision would shrink or shift what is
    scored, so it is refused, never scored."""

    if not isinstance(stream, BookStream):
        raise TypeError(f"stream must be a BookStream, got {type(stream).__name__}")
    stage = Stage(stage)
    start, end = stage_bounds(stage, catchup_end=catchup_end)
    weeks = tuple(week for week in stream.weeks if start <= week.decision_time < end)
    expected = list(stage_mondays(stage, catchup_end=catchup_end))
    found = [week.decision_time for week in weeks]
    if found != expected:
        extra = sorted(set(found) - set(expected))
        absent = sorted(set(expected) - set(found))
        raise ValueError(
            f"the stream's decisions in the {stage.value} window [{start}, {end}) are not its "
            f"{len(expected)} Mondays: {len(found)} decisions, {len(absent)} Mondays missing "
            f"(first {_first(absent)}), {len(extra)} decisions off them (first {_first(extra)})"
        )
    return weeks


def evaluate_stream(
    stream: BookStream,
    store: CausalStore,
    *,
    stage: Stage,
    catchup_end: pd.Timestamp | None = None,
    config: EngineConfig | None = None,
) -> tuple[dict[float, SimResult], dict[float, dict]]:
    """The engine over ``stage``'s window, flat at the initial equity, at every
    ``POLICY.costs.cost_multipliers``; returns the runs and their ``metrics.summary``, keyed by
    multiplier.

    The market holds the symbols of the stage's valid books (BTC alone for a stream of cash weeks)
    with the participation prefix of ``config`` (the policy's by default). The summaries carry
    the market (the no-stop counterfactual) and the BTC regime labels; a DSR is not part of them,
    since it needs a trial count the stream does not know.
    """

    stage = Stage(stage)
    if stage not in EVALUATED_STAGES:
        names = ", ".join(s.value for s in EVALUATED_STAGES)
        raise ValueError(f"the {stage.value} stage is not scored from a stream; scored: {names}")
    start, end = stage_bounds(stage, catchup_end=catchup_end)
    weeks = stage_weeks(stream, stage, catchup_end=catchup_end)
    if config is None:
        config = EngineConfig.from_policy()
    elif not isinstance(config, EngineConfig):
        raise TypeError(f"config must be an EngineConfig, got {type(config).__name__}")
    held = sorted(
        {p.symbol for week in weeks if week.status == "valid" for p in week.book.positions}
    )
    symbols = held or [store.benchmarks["BTC"]]
    market = load_market(
        store, start, end, symbols, prefix_hours=config.participation_lookback_hours
    )
    regimes = btc_regimes(store, end)
    results: dict[float, SimResult] = {}
    summaries: dict[float, dict] = {}
    for multiplier in POLICY.costs.cost_multipliers:
        m = float(multiplier)
        result = simulate(weeks, market, start=start, end=end, cost_multiplier=m, config=config)
        results[m] = result
        summaries[m] = metrics.summary(result, weeks, stage=stage, regimes=regimes, market=market)
    return results, summaries


def strict_json(value: object) -> object:
    """``value`` as strict JSON (ruling R-JOURNAL-NAN): NaN and infinities become ``None``, numpy
    scalars plain numbers, tuples lists, timestamps ISO strings and paths strings. Anything else
    that is not JSON is a ``TypeError``."""

    if value is None or isinstance(value, str):
        return value
    if value is pd.NaT:
        return None
    if isinstance(value, bool | np.bool_):
        return bool(value)
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): strict_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [strict_json(item) for item in value]
    raise TypeError(f"{type(value).__name__} is not JSON: {value!r}")


# --------------------------------------------------------------------------------------------------
# helpers


def _whole_hour(value: object, name: str) -> pd.Timestamp:
    stamp = aware_utc(value, name)  # type: ignore[arg-type]
    if stamp != stamp.floor("h"):
        raise ValueError(f"{name} {stamp} is not a whole hour")
    return stamp


def _symbol_list(symbols: object) -> list[str]:
    if isinstance(symbols, str | bytes) or not isinstance(symbols, Iterable):
        raise TypeError(f"symbols must be a sequence of symbol names, got {symbols!r}")
    names = list(symbols)
    if not names:
        raise ValueError("a market needs at least one symbol")
    for name in names:
        if not (isinstance(name, str) and name):
            raise ValueError(f"a symbol is a non-empty string, got {name!r}")
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ValueError(f"the symbols name {repeated} twice")
    return names


def _funding(
    frame: pd.DataFrame,
    hours: pd.DatetimeIndex,
    position: Mapping[str, int],
    first: pd.Timestamp,
    end: pd.Timestamp,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The funding events of the market's symbols in ``[first, end)``, each in its floor hour."""

    times = frame["funding_time"]
    rows = frame.loc[frame["symbol"].isin(list(position)) & (times >= first) & (times < end)]
    return (
        floor_hour_index(hours, rows["funding_time"]),
        np.array([position[str(symbol)] for symbol in rows["symbol"]], dtype=np.int64),
        rows["rate"].to_numpy(dtype=np.float64),
        rows["mark_price"].to_numpy(dtype=np.float64),
    )


def _exits(
    store: CausalStore, position: Mapping[str, int], end: pd.Timestamp
) -> tuple[tuple[DelistingExit, ...], tuple[MinuteWindow, ...]]:
    """The delisting exits of the market's symbols before ``end``, and their notices' 1m windows
    (by notice *and* symbol: one notice can name several symbols, ruling R-1M-KEY)."""

    frame = store.raw_table("exits")
    rows = frame.loc[frame["symbol"].isin(list(position)) & (frame["exit_time"] < end)]
    if rows.empty:
        return (), ()
    notices = store.raw_table("notices")
    announced = {
        (str(notice_id), str(symbol)): pd.Timestamp(when)
        for notice_id, symbol, when in zip(
            notices["notice_id"], notices["symbol"], notices["announced_at"], strict=True
        )
    }
    settlements = in_force_settlements(notices)
    exits: list[DelistingExit] = []
    for notice_id, symbol, exit_time, price in zip(
        rows["notice_id"], rows["symbol"], rows["exit_time"], rows["price"], strict=True
    ):
        key = (str(notice_id), str(symbol))
        if key not in announced:
            raise ValueError(f"the exit of {key[1]} names notice {key[0]}, which is not a notice")
        exits.append(
            DelistingExit(
                notice_id=key[0],
                symbol=key[1],
                announced_at=announced[key],
                exit_time=pd.Timestamp(exit_time),
                exit_price=None if pd.isna(price) else float(price),
                settlement_at=settlements[key],
            )
        )

    minutes = store.raw_table("klines_1m_events")
    wanted = {(exit_.notice_id, exit_.symbol) for exit_ in exits}
    keys = list(zip(minutes["notice_id"].tolist(), minutes["symbol"].tolist(), strict=True))
    chosen = minutes.loc[[key in wanted for key in keys]]
    windows = tuple(
        MinuteWindow(
            notice_id=str(notice_id),
            symbol=str(symbol),
            open_time=pd.DatetimeIndex(group["open_time"]),
            open=group["open"].to_numpy(dtype=np.float64),
            high=group["high"].to_numpy(dtype=np.float64),
            low=group["low"].to_numpy(dtype=np.float64),
            trades=group["trades"].to_numpy(dtype=np.float64),
        )
        for (notice_id, symbol), group in chosen.groupby(["notice_id", "symbol"], sort=True)
    )
    return tuple(exits), windows


def _terminations(
    frame: pd.DataFrame, position: Mapping[str, int], first: pd.Timestamp, end: pd.Timestamp
) -> dict[str, pd.Timestamp]:
    """The no-notice terminations of the market's symbols whose last real bar is a market hour."""

    when = frame["last_real_bar"]
    rows = frame.loc[frame["symbol"].isin(list(position)) & (when >= first) & (when < end)]
    repeated = sorted(set(rows.loc[rows["symbol"].duplicated(), "symbol"]))
    if repeated:
        raise ValueError(f"{repeated} terminate twice inside one market")
    return {
        str(symbol): pd.Timestamp(last)
        for symbol, last in zip(rows["symbol"], rows["last_real_bar"], strict=True)
    }


def _first(stamps: list[pd.Timestamp]) -> str:
    return stamps[0].isoformat() if stamps else "none"


__all__ = [
    "BAR_ARRAYS",
    "EVALUATED_STAGES",
    "btc_regimes",
    "evaluate_stream",
    "in_force_settlements",
    "load_market",
    "stage_weeks",
    "strict_json",
]
