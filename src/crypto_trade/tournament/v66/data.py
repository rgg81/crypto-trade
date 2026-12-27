"""V66's stores: the visible coins, the hidden coins, and the spot market before futures data.

All three are ordinary V9 generations, so the engine, the exam and the kit read them unchanged.
Lists come from volumes only. Nothing here computes a return.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import io
import zipfile
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.classification import symbol_policy_violations
from crypto_trade.tournament.v9.datasets import SPECS
from crypto_trade.tournament.v9.lifecycle import notices_from_frame
from crypto_trade.tournament.v9.policy import POLICY, UniverseRule, policy_sha256
from crypto_trade.tournament.v9.sdk.api import BAR_FIELDS
from crypto_trade.tournament.v9.snapshot import (
    EXTRA_TABLES,
    TIME_COLUMN,
    _freeze,
    _libraries,
    _Panel,
    _restrict,
)
from crypto_trade.tournament.v9.store import (
    ARRAYS,
    BENCHMARKS,
    SCHEMA,
    CausalStore,
    format_time,
    instant_us,
)
from crypto_trade.tournament.v9.universe import exclusions_for, seasoned_membership

HOUR_US = 3_600_000_000
BUCKET = 8  # hours in one of the universe rule's buckets
TOP, NEXT = POLICY.universe, dataclasses.replace(POLICY.universe, persistence_rank=120)
NOT_COINS = frozenset({"WBTC", "BTCB", "EUR", "GBP", "AUD", "BGBP", "BKRW", "USDSB"})
SETTLED_IN = pd.Timedelta(days=30)  # a USDT pair gives the price once it is this old
MINIMUM_SATOSHI = 100
GONE_AFTER = pd.Timedelta(days=7)
STRAY_GAP = pd.Timedelta(days=4)


def hidden(symbol: str) -> bool:
    """Is this coin in the third that teams never see? Every life of a ticker is on one side."""

    if symbol in BENCHMARKS.values():
        return False
    ticker = symbol.split("@")[0]
    return int(hashlib.sha256(f"top40-v66:{ticker}".encode()).hexdigest(), 16) % 3 == 0


def weekly_list(
    hours: pd.DatetimeIndex,
    symbols: Sequence[str],
    quote_volume: np.ndarray,
    contracts: pd.DataFrame,
    exclusions: Callable[[pd.Timestamp], frozenset[str]],
    weeks: Iterable[pd.Timestamp],
    rule: UniverseRule = TOP,
) -> pd.DataFrame:
    """The ``membership`` rows of ``weeks``, ranked among ``symbols`` only."""

    buckets = len(hours) // BUCKET
    volume = quote_volume[: buckets * BUCKET].reshape(buckets, BUCKET, -1).sum(axis=1)
    rows, cols = np.nonzero(np.isfinite(volume))  # NaN unless all 8 hours exist
    bars = pd.DataFrame(
        {
            "open_time": hours[::BUCKET][rows],
            "symbol": pd.array(np.array(symbols, dtype=object)[cols], dtype="str"),
            "quote_volume": volume[rows, cols],
        }
    )
    return seasoned_membership(bars, contracts, list(weeks), rule=rule, exclusions=exclusions)


def mondays(start: pd.Timestamp, end: pd.Timestamp) -> list[pd.Timestamp]:
    return list(pd.date_range(start, end, freq="W-MON", inclusive="left", unit="us"))


def _header(start, end, symbols, *, lag, policy, sources) -> dict:
    return {
        "schema": SCHEMA,
        "kind": "generation",
        "parent": None,
        "start": format_time(start),
        "end": format_time(end),
        "cut": None,
        "shape": [int((end - start) / pd.Timedelta(hours=1)), len(symbols)],
        "benchmarks": dict(BENCHMARKS),
        "oi_available_lag_minutes": lag,
        "policy_sha256": policy,
        "sources": sources,
        "libraries": _libraries(),
        "dropped": {},
    }


def half(
    live: Path, out_root: Path, *, start: pd.Timestamp, end: pd.Timestamp, secret: bool
) -> str:
    """Freeze the futures market of the hidden (``secret``) or the visible coins; return its id.

    BTC and ETH are in both stores, because every book may read them as benchmarks. Only the
    visible list can hold them.
    """

    store = CausalStore.open(live, verify="appendlog")
    if not store.start <= start < end <= store.end:
        raise ValueError(f"{start}..{end} is outside the live store's {store.start}..{store.end}")
    first, last = (int((t - store.start) / pd.Timedelta(hours=1)) for t in (start, end))
    traded = np.isfinite(store.raw_array("bars/close")[first:last]).any(axis=0)
    keep = [
        column
        for column, symbol in enumerate(store.symbols)
        if traded[column] and (hidden(symbol) == secret or symbol in BENCHMARKS.values())
    ]
    cols = sorted(keep, key=store.symbols.__getitem__)
    symbols = [store.symbols[column] for column in cols]

    def cut(name: str) -> np.ndarray:
        if name.startswith("oi/"):  # open interest does not exist in this edition
            return np.full((last - first, len(cols)), np.nan)
        return np.array(store.raw_array(name)[first:last][:, cols])

    raw = {name: store.raw_table(name) for name in TIME_COLUMN}
    own = {
        name: table[table["symbol"].isin(symbols)].reset_index(drop=True)
        for name, table in raw.items()
    }
    listed = [i for i, symbol in enumerate(symbols) if hidden(symbol) == secret]
    names = [symbols[i] for i in listed]
    # the lists of the first weeks need the volumes before ``start``
    volume = np.array(store.raw_array("bars/quote_volume")[:last][:, [cols[i] for i in listed]])
    own["membership"] = weekly_list(
        store.hours[:last],
        names,
        volume,
        own["contracts"],
        exclusions_for(own["contracts"], notices_from_frame(own["notices"])),
        mondays(start, end),
    )
    start_us, end_us = instant_us(start), instant_us(end)
    tables = _restrict(own, horizon_us=end_us, symbols=set(symbols), start_us=start_us)
    arrays = {name: functools.partial(cut, name) for name in ARRAYS}
    live_manifest = store.manifest
    header = _header(
        start,
        end,
        symbols,
        lag=live_manifest["oi_available_lag_minutes"],
        policy=live_manifest["policy_sha256"],
        sources={
            "v66": {"part": "hidden coins" if secret else "visible coins", "live": store.id},
            **{k: v for k, v in live_manifest.items() if k.endswith("_classification")},
        },
    )
    return _freeze(out_root, _Panel(start_us, end_us, symbols, arrays, tables), header, prefix="")


# --------------------------------------------------------------------------------------------------
# the spot market


def read_pair(folder: Path, pair: str, hours: pd.DatetimeIndex) -> pd.DataFrame | None:
    """All archived hours of one pair on the grid ``hours``; hours without a bar are NaN."""

    parts = []
    for path in sorted(folder.glob(f"{pair}-1h-*.zip")):
        with zipfile.ZipFile(path) as archive:
            body = archive.read(archive.namelist()[0])
        parts.append(pd.read_csv(io.BytesIO(body), header=None, usecols=range(11)))
    if not parts:
        return None
    raw = pd.concat(parts, ignore_index=True).astype(float)
    raw.columns = ["time", *BAR_FIELDS[:5], "_", *BAR_FIELDS[5:]]
    # after an outage some bars start inside an hour
    raw.index = pd.to_datetime(raw["time"], unit="ms", utc=True).dt.floor("h")
    how = {"open": "first", "high": "max", "low": "min", "close": "last"}
    bars = raw.groupby(level=0).agg({f: how.get(f, "sum") for f in BAR_FIELDS})
    bars = bars[(bars[["open", "high", "low", "close"]] > 0).all(axis=1)]
    return bars.reindex(hours)


def without_stray_end(bars: pd.DataFrame) -> pd.DataFrame:
    """Drop the archive's single hours of volume weeks after a coin stopped trading.

    The engine would hold such a coin until that hour instead of closing it when trading stopped.
    """

    traded = bars.index[bars["volume"] > 0]
    after_gap = traded[1:][traded[1:] - traded[:-1] >= STRAY_GAP]
    if len(after_gap) and (traded >= after_gap[-1]).sum() < 24:
        return bars[bars.index < after_gap[-1]].reindex(bars.index)
    return bars


def dollar_bars(
    against_btc: pd.DataFrame | None, against_usdt: pd.DataFrame | None, bitcoin: pd.DataFrame
) -> tuple[pd.DataFrame, pd.Series]:
    """One coin's bars in dollars, and the hours whose price comes from the Bitcoin pair.

    The USDT pair gives the price once it is 30 days old and traded in that hour, the Bitcoin pair
    before. Volumes of both pairs are added.
    """

    mean = (bitcoin["open"] + bitcoin["close"]) / 2
    empty = pd.DataFrame(np.nan, bitcoin.index, list(BAR_FIELDS))
    btc, usdt = (empty if bars is None else bars for bars in (against_btc, against_usdt))
    converted = btc.copy()
    converted["open"] = btc["open"] * bitcoin["open"]
    converted["close"] = btc["close"] * bitcoin["close"]
    ends = converted[["open", "close"]]
    converted["high"] = np.maximum(btc["high"] * mean, ends.max(axis=1))
    converted["low"] = np.minimum(btc["low"] * mean, ends.min(axis=1))
    for field in ("quote_volume", "taker_buy_quote_volume"):
        converted[field] = btc[field] * mean
    direct = usdt["close"].notna() & (usdt["volume"] > 0)
    if direct.any():
        direct &= bitcoin.index >= usdt["close"].first_valid_index() + SETTLED_IN
    use_usdt = direct | (converted["close"].isna() & usdt["close"].notna())
    bars = converted.where(~use_usdt, usdt)
    for field in BAR_FIELDS[4:]:
        bars[field] = converted[field].add(usdt[field], fill_value=0.0)
    bars = without_stray_end(bars)
    return bars.where(bars["close"].notna()), ~use_usdt & bars["close"].notna()


def spot(folder: Path, out_root: Path, start: pd.Timestamp, end: pd.Timestamp) -> dict[str, str]:
    """Freeze the spot market: ``{"top": id, "next": id}``, the 40 largest coins and the next 40."""

    hours = pd.date_range(start, end, freq="h", inclusive="left", unit="us")
    pairs = {path.name.split("-")[0] for path in folder.glob("*.zip")}
    bases = {pair.removesuffix("USDT") for pair in pairs if pair.endswith("USDT")}
    bases |= {pair.removesuffix("BTC") for pair in pairs if pair.endswith("BTC")}
    coins = sorted(
        base
        for base in bases
        if base not in NOT_COINS and not symbol_policy_violations(f"{base}USDT")
    )
    bitcoin = read_pair(folder, "BTCUSDT", hours)
    if bitcoin is None:
        raise ValueError(f"no BTCUSDT in {folder}")
    values, satoshi, symbols = {f: [] for f in BAR_FIELDS}, [], []
    for base in coins:
        if base == "BTC":
            bars, by_btc = bitcoin, pd.Series(False, hours)
        else:
            pair = read_pair(folder, f"{base}BTC", hours)
            bars, by_btc = dollar_bars(pair, read_pair(folder, f"{base}USDT", hours), bitcoin)
        if bars["close"].isna().all():
            continue
        symbols.append(f"{base}USDT")
        # the last price came from the Bitcoin pair, and one step of it is more than 1%
        low = by_btc & (bars["close"] / bitcoin["close"] * 1e8 < MINIMUM_SATOSHI)
        satoshi.append(low.astype(float).where(bars["close"].notna()).ffill().to_numpy() == 1)
        for field in BAR_FIELDS:
            values[field].append(bars[field].to_numpy(float))
    order = np.argsort(np.array(symbols, dtype=object))
    symbols = [symbols[i] for i in order]
    grid = {f: np.column_stack([values[f][i] for i in order]) for f in BAR_FIELDS}
    coarse = np.column_stack([satoshi[i] for i in order])
    tables = _spot_tables(hours, symbols, grid["close"], grid["volume"], end)

    def too_coarse(week: pd.Timestamp) -> frozenset[str]:
        row = int((week - start) / pd.Timedelta(hours=1)) - 1
        return frozenset(np.array(symbols, dtype=object)[coarse[row]]) if row >= 0 else frozenset()

    weeks = mondays(start + pd.Timedelta(days=1), end)
    args = (hours, symbols, grid["quote_volume"], tables["contracts"])
    lists = {"top": weekly_list(*args, too_coarse, weeks, TOP)}
    in_top = {week: frozenset(rows["symbol"]) for week, rows in lists["top"].groupby("week")}
    lists["next"] = weekly_list(
        *args, lambda week: too_coarse(week) | in_top.get(week, frozenset()), weeks, NEXT
    )
    shape = (len(hours), len(symbols))
    arrays = {f"bars/{f}": functools.partial(np.array, grid[f]) for f in BAR_FIELDS}
    arrays["traded"] = lambda: grid["volume"] > 0
    arrays |= {n: functools.partial(np.full, shape, np.nan) for n in ARRAYS if n.startswith("oi/")}
    found = {}
    for part, membership in lists.items():
        header = _header(
            start,
            end,
            symbols,
            lag=POLICY.lifecycle.oi_available_lag_minutes,
            policy=policy_sha256(),
            sources={"v66": {"part": f"hidden era, {part} 40", "archive": _digest(folder)}},
        )
        panel = _Panel(
            instant_us(start), instant_us(end), symbols, arrays, tables | {"membership": membership}
        )
        found[part] = _freeze(out_root, panel, header, prefix="")
    return found


def _digest(folder: Path) -> str:
    """Of every archive's name and content."""

    digest = hashlib.sha256()
    for path in sorted(folder.glob("*.zip")):
        digest.update(path.name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _spot_tables(hours, symbols, close, volume, end) -> dict[str, pd.DataFrame]:
    """Contracts and coins that vanished; the tables a spot market does not have stay empty."""

    def empty(name: str) -> pd.DataFrame:
        kinds = {"ts": "datetime64[us, UTC]", "str": "str"}
        columns = (SPECS.get(name) or EXTRA_TABLES[name]).columns
        return pd.DataFrame({c: pd.Series([], dtype=kinds.get(k, k)) for c, k in columns})

    real = np.isfinite(close)
    first = hours[real.argmax(axis=0)]
    last = hours[len(hours) - 1 - (real & (volume > 0))[::-1].argmax(axis=0)]
    names = pd.array(symbols, dtype="str")
    contracts = pd.DataFrame(
        {
            "symbol": names,
            "base": pd.array([s.removesuffix("USDT") for s in symbols], dtype="str"),
            "onboard_time": first,
            "first_bar": first,
            "last_real_bar": last,
            "eligible": True,
            "reasons": pd.array([""] * len(symbols), dtype="str"),
            "archive_only": True,
        }
    )
    gone = contracts.loc[last < end - GONE_AFTER, ["symbol", "last_real_bar"]]
    tables = {name: empty(name) for name in ("funding", "notices", "klines_1m_events", "exits")}
    return tables | {"contracts": contracts, "terminations": gone.reset_index(drop=True)}
