"""Frozen V9 data: generations, IS mounts, the sealed partition (spec §5 step 8, §10; Task 12).

**A generation** (``data/top40v9/gen/<generation_id>/``) is the organizer's frozen record of the
canonical datasets through ``end``: the rows that were final before ``end``. The one exception is
``contracts``, kept whole: an organizer record that can carry facts from after ``end`` (listing
dates, last real bars, archive-only flags). No store answer reads it, and a mount drops it.

A symbol's funding and OI rows outside its life are dropped, and counted under the manifest's
``dropped`` (ruling R-SNAPSHOT-PRELAUNCH-FUNDING): rows in an hour before its first bar (Binance
publishes pre-launch funding placeholders) or after its last real (traded) bar (stubs). Neither is
ever charged; an event inside the first or the last bar's own hour is kept. So any ``start`` and
``end`` pass the check that every funding and OI row names a symbol with a bar on the grid.

- ``hours.npy``: int64 µs, the hourly grid ``[start, end)`` (``start`` defaults to the warm-up).
- ``symbols.json``: every symbol with a bar on the grid, sorted.
- ``bars/<field>.npy``: float64 ``(H, S)`` for each ``BAR_FIELDS`` entry, NaN where there is no bar.
- ``traded.npy``: bool ``(H, S)``, ``volume > 0``.
- ``oi/{oi,oi_value}.npy``: float64 ``(H, S)`` by bucket hour; a bucket only if it was available
  (``hour + 1h + lag``) before ``end``.
- ``funding``, ``membership``, ``notices``, ``contracts``, ``klines_1m_events``, ``exits`` (exit
  quotes) and ``terminations`` (no-notice) as zstd Parquet.
- ``manifest.json``: canonical JSON with each file's sha256, size, shape or row count and time
  span; the policy digest and OI lag; the numpy, pandas and pyarrow versions that wrote the files;
  the funding and OI rows dropped outside their symbols' lives (below); and the digest of every
  file in the canonical directory (the inputs and the Tasks 3-11 reports kept beside them). The
  generation id is its sha256.

Files are 0444 and directories 0555. A directory is assembled under a temporary name and renamed
into place, never rewritten; rebuilding the same id verifies the frozen copy and returns its id.
Nothing in a manifest depends on paths, mtimes or the clock, so the same inputs give the same id
**under the same libraries**: the Parquet bytes embed pyarrow's ``created_by`` and the pandas
version, so another numpy, pandas or pyarrow writes other bytes and another id (the manifest names
the versions, and a rebuild that must reproduce an id needs them).

**An IS mount** (``data/top40v9/mounts/is-<mount_id>/``) is a frozen directory cut at ``cut`` by the
same rule: hours before it, funding before it, OI available before it, weeks before it, notices
announced before it, 1m bars and exits before it (an exit keeps its price only if the minute it
filled at is before it), and only the symbols a decision before the cut can be exposed to
(members and noticed symbols before it, and the benchmarks). A no-notice termination is kept only
once it is confirmable before the cut: its last real bar plus the termination gap (the 7 days with
no bar that make it a termination) is before the cut (ruling R-MOUNT-TERMINATIONS). It holds no
``contracts``: their listing dates, last bars and archive-only flags are facts from after the cut.
For any request before the cut, a store over the mount answers exactly as one over its parent.

**The sealed partition** is the full generation, released only against a freeze record that
verifies and binds that generation's id.

The canonical inputs are ``<name>.parquet`` for the seven ``datasets.SPECS`` and the two
``EXTRA_TABLES`` (exit quotes and no-notice terminations), each validated, then cross-checked:
OI availability follows the policy lag, funding hours are the floors of their times, members and
events name symbols with bars, membership weeks are Mondays with ranks ``1..n``, every 1m window
and exit belongs to a notice (keyed by notice *and* symbol, ruling R-1M-KEY), every exit price is
the open of the first traded 1m bar at or after its exit time, and every traded bar is a real bar.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import os
import shutil
import stat
import tempfile
import types
from collections.abc import Callable, Mapping
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.datasets import (
    SPECS,
    STRING,
    TIMESTAMP,
    DatasetError,
    DatasetSpec,
    validate_frame,
)
from crypto_trade.tournament.v9.freeze_record import FreezeRecordError, verify_freeze_record
from crypto_trade.tournament.v9.partitions import current_windows
from crypto_trade.tournament.v9.policy import POLICY, policy_sha256
from crypto_trade.tournament.v9.sdk.api import BAR_FIELDS, OI_FIELDS
from crypto_trade.tournament.v9.store import (
    APPEND_LOG,
    BENCHMARKS,
    MANIFEST,
    MOUNT_PREFIX,
    MOUNT_TABLES,
    SCHEMA,
    US_PER_HOUR,
    CausalStore,
    GenerationError,
    canonical_json,
    format_time,
    instant_us,
    sha256_file,
    to_us,
    verify_root,
)
from crypto_trade.tournament.v9.windows import mondays, utc

EXTRA_TABLES: Mapping[str, DatasetSpec] = types.MappingProxyType(
    {
        "exits": DatasetSpec(
            name="exits",
            columns=(("notice_id", "str"), ("symbol", "str"), ("exit_time", "ts"), ("price", "f8")),
            key=("notice_id", "symbol"),
            event_time="exit_time",
            available_time=None,  # NaN price: no traded 1m bar at or after the exit time
        ),
        "terminations": DatasetSpec(
            name="terminations",
            columns=(("symbol", "str"), ("last_real_bar", "ts")),
            key=("symbol", "last_real_bar"),
            event_time="last_real_bar",
            available_time=None,
        ),
    }
)
CANONICAL_INPUTS = (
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
TIME_COLUMN = {
    "funding": "funding_time",
    "membership": "week",
    "notices": "announced_at",
    "contracts": "onboard_time",
    "klines_1m_events": "open_time",
    "exits": "exit_time",
    "terminations": "last_real_bar",
}
_NUMPY = {"f8": np.dtype("float64"), "i8": np.dtype("int64"), "bool": np.dtype("bool")}
_US_PER_MINUTE = 60_000_000
# The gap that makes a contract's last real bar a no-notice termination: Task 7's
# ``lifecycle.terminations(..., gap_days=7)``. A mount keeps a termination only once its last real
# bar plus this gap is before the cut, i.e. once it could have been known (R-MOUNT-TERMINATIONS).
TERMINATION_GAP_DAYS = POLICY.lifecycle.termination_gap_days


class SealedAccessError(PermissionError):
    """The sealed partition stays closed: no freeze record that verifies and binds it."""


# --------------------------------------------------------------------------------------------------
# validation


def validate_table(name: str, frame: pd.DataFrame) -> pd.DataFrame:
    """``frame`` itself if it is canonical for ``name`` (a dataset or an ``EXTRA_TABLES`` entry),
    by the dataset rules: exact columns and dtypes, no null key or time, sorted unique key."""

    if name in SPECS:
        return validate_frame(name, frame)
    spec = EXTRA_TABLES.get(name)
    if spec is None:
        raise DatasetError(f"unknown table {name!r}")
    if not isinstance(frame, pd.DataFrame):
        raise DatasetError(f"{name}: expected a DataFrame, got {type(frame).__name__}")
    expected = [column for column, _ in spec.columns]
    if list(frame.columns) != expected:
        raise DatasetError(f"{name}: columns {list(frame.columns)} are not {expected}")
    problems = [
        f"{column} is {frame[column].dtype!r}, needs {kind}"
        for column, kind in spec.columns
        if not _canonical_dtype(frame[column].dtype, kind)
    ]
    if problems:
        raise DatasetError(f"{name}: non-canonical dtypes: {'; '.join(problems)}")
    nulls = {
        column: int(count)
        for column in dict.fromkeys([*spec.key, spec.event_time])
        if (count := frame[column].isna().sum())
    }
    if nulls:
        raise DatasetError(f"{name}: null values in key or time columns: {nulls}")
    if frame.duplicated(list(spec.key)).any():
        raise DatasetError(f"{name}: duplicate key {spec.key}")
    if len(frame) > 1:
        codes = [pd.factorize(frame[column], sort=True)[0] for column in spec.key]
        if not np.array_equal(np.lexsort(codes[::-1]), np.arange(len(frame))):
            raise DatasetError(f"{name}: rows are not sorted by key {spec.key}")
    return frame


def _canonical_dtype(dtype: object, kind: str) -> bool:
    if kind == "ts":
        return isinstance(dtype, pd.DatetimeTZDtype) and dtype == TIMESTAMP
    if kind == "str":
        return isinstance(dtype, pd.StringDtype) and dtype == STRING
    return isinstance(dtype, np.dtype) and dtype == _NUMPY[kind]


def verify_generation(root: Path, *, expected_id: str | None = None) -> dict:
    """Re-hash a generation or mount against its manifest; return the manifest with its ``id``.

    The id is anchored to the directory name (``<id>``, ``is-<id>``) or to ``expected_id``;
    anything else raises ``GenerationError``."""

    return verify_root(Path(root), expected_id=expected_id)


# --------------------------------------------------------------------------------------------------
# panels: what a frozen directory will hold


@dataclasses.dataclass
class _Panel:
    start_us: int
    end_us: int  # the horizon
    symbols: list[str]
    arrays: dict[str, Callable[[], np.ndarray]]  # built one at a time while writing
    tables: dict[str, pd.DataFrame]
    dropped: dict[str, dict[str, int]] = dataclasses.field(default_factory=dict)


def _whole_hour(value: object, name: str) -> pd.Timestamp:
    if not isinstance(value, pd.Timestamp):
        raise TypeError(f"{name} must be a pandas Timestamp, got {type(value).__name__}: {value!r}")
    if value.tzinfo is None:
        raise ValueError(f"{name} {value} is naive; use UTC")
    if value.value % (US_PER_HOUR * 1000):
        raise ValueError(f"{name} {value} is not a whole hour")
    return value.tz_convert("UTC").as_unit("us")


def _scatter(
    rows: np.ndarray, cols: np.ndarray, values: Callable[[], np.ndarray], shape: tuple[int, int]
) -> np.ndarray:
    array = np.full(shape, np.nan)
    array[rows, cols] = values()
    return array


def _traded(rows: np.ndarray, cols: np.ndarray, volume: np.ndarray, shape) -> np.ndarray:
    array = np.zeros(shape, dtype=bool)
    array[rows, cols] = volume > 0
    return array


def _fills(exits: pd.DataFrame, minutes: pd.DataFrame) -> np.ndarray:
    """Per exit, the row in ``minutes`` of the first traded 1m bar at or after its exit time in
    its own ``(notice_id, symbol)`` window (ruling R-1M-KEY), or -1 when there is none."""

    fills = np.full(len(exits), -1, dtype=np.int64)
    if not len(exits) or not len(minutes):
        return fills
    notice = minutes["notice_id"].to_numpy(dtype=object)
    symbol = minutes["symbol"].to_numpy(dtype=object)
    opened = to_us(minutes["open_time"])
    traded = minutes["trades"].to_numpy() > 0
    cuts = np.flatnonzero((notice[1:] != notice[:-1]) | (symbol[1:] != symbol[:-1])) + 1
    spans = {
        (notice[a], symbol[a]): (int(a), int(b))
        for a, b in zip([0, *cuts], [*cuts, len(notice)], strict=True)
    }
    exit_us = to_us(exits["exit_time"])
    keys = zip(exits["notice_id"].tolist(), exits["symbol"].tolist(), strict=True)
    for row, key in enumerate(keys):
        span = spans.get(key)
        if span is None:
            continue
        a, b = span
        first = a + int(np.searchsorted(opened[a:b], exit_us[row], side="left"))
        hits = np.flatnonzero(traded[first:b])
        if hits.size:
            fills[row] = first + int(hits[0])
    return fills


def _pairs(frame: pd.DataFrame) -> set[tuple[str, str]]:
    return set(zip(frame["notice_id"].tolist(), frame["symbol"].tolist(), strict=True))


def _restrict(
    tables: Mapping[str, pd.DataFrame],
    *,
    horizon_us: int,
    symbols: set[str],
    start_us: int | None,
    termination_gap_us: int = 0,
) -> dict[str, pd.DataFrame]:
    """Every table row final before ``horizon_us`` (and from ``start_us`` for the gridded
    tables), for ``symbols``. An exit keeps its price only if its fill minute is before the
    horizon; a 1m window or exit survives only with its notice; a termination survives only if
    its last real bar plus ``termination_gap_us`` is before the horizon."""

    out: dict[str, pd.DataFrame] = {}
    funding = tables["funding"]
    stamps = to_us(funding["funding_time"])
    keep = (stamps < horizon_us) & funding["symbol"].isin(symbols).to_numpy()
    if start_us is not None:
        keep &= stamps >= start_us
    out["funding"] = funding[keep]

    membership = tables["membership"]
    weeks = to_us(membership["week"])
    keep = (weeks < horizon_us) & membership["symbol"].isin(symbols).to_numpy()
    if start_us is not None:
        keep &= weeks >= start_us
    out["membership"] = membership[keep]

    notices = tables["notices"]
    out["notices"] = notices[to_us(notices["announced_at"]) < horizon_us]
    if start_us is not None:
        out["notices"] = out["notices"][
            to_us(out["notices"]["announced_at"]) >= start_us
        ]
    kept = _pairs(out["notices"])

    minutes = tables["klines_1m_events"]
    keep = (to_us(minutes["open_time"]) < horizon_us) & minutes["symbol"].isin(symbols).to_numpy()
    if start_us is not None:
        keep &= to_us(minutes["open_time"]) >= start_us
    keep &= np.array([pair in kept for pair in _pairs_list(minutes)], dtype=bool)
    out["klines_1m_events"] = minutes[keep]

    exits = tables["exits"].copy()
    fills = _fills(exits, minutes)
    opened = to_us(minutes["open_time"])
    late = np.array([fill >= 0 and opened[fill] >= horizon_us for fill in fills], dtype=bool)
    exits.loc[late, "price"] = np.nan
    keep = (to_us(exits["exit_time"]) < horizon_us) & exits["symbol"].isin(symbols).to_numpy()
    if start_us is not None:
        keep &= to_us(exits["exit_time"]) >= start_us
    keep &= np.array([pair in kept for pair in _pairs_list(exits)], dtype=bool)
    out["exits"] = exits[keep]

    terminations = tables["terminations"]
    keep = to_us(terminations["last_real_bar"]) + termination_gap_us < horizon_us
    if start_us is not None:
        keep &= to_us(terminations["last_real_bar"]) >= start_us
    out["terminations"] = terminations[keep & terminations["symbol"].isin(symbols).to_numpy()]
    if "contracts" in tables:
        out["contracts"] = tables["contracts"]
    return {name: validate_table(name, frame.reset_index(drop=True)) for name, frame in out.items()}


def _pairs_list(frame: pd.DataFrame) -> list[tuple[str, str]]:
    return list(zip(frame["notice_id"].tolist(), frame["symbol"].tolist(), strict=True))


# --------------------------------------------------------------------------------------------------
# the generation


def _read_input(directory: Path, name: str) -> pd.DataFrame:
    path = directory / f"{name}.parquet"
    if not path.is_file():
        raise GenerationError(f"the canonical input {name} is missing: {path}")
    return validate_table(name, pd.read_parquet(path))


def _notice_availability_sources(directory, frame):
    from .acquire.notice_availability import generation_marker

    return generation_marker(directory, frame)


def _unobserved_sources(directory, frames, *, start, end):
    from .unobserved import generation_marker

    return generation_marker(directory, frames, start=start, end=end)


def _identity_sources(directory, frames):
    from .life_identity import generation_marker

    return generation_marker(directory, frames)


def _inactive_funding_sources(directory, frames, *, start, end):
    from . import inactive_funding

    marker = inactive_funding.generation_marker(directory, frames, start=start, end=end)
    return {} if marker is None else {inactive_funding.MARKER_KEY: marker}


def _mount_sources(parent, panel, cut):
    from .unobserved import MARKER_KEY, prefix_marker

    sources = parent.get("sources", {})
    result = {
        key: sources[key]
        for key in (
            "notice_availability_classification",
            "contract_identity_classification",
            "inactive_funding_domain_classification",
        )
        if key in sources
    }
    if MARKER_KEY in sources:
        result[MARKER_KEY] = prefix_marker(
            sources[MARKER_KEY],
            start=parent["start"],
            cut=cut,
            symbols=panel.symbols,
            parent_cut=parent.get("cut"),
        )
    return result


def _receipts(directory: Path) -> dict[str, dict[str, object]]:
    """The digest of every file in the canonical directory, by relative path (dotfiles aside)."""

    receipts: dict[str, dict[str, object]] = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if any(part.startswith(".") for part in relative.parts) or not path.is_file():
            continue
        receipts[relative.as_posix()] = {"bytes": path.stat().st_size, "sha256": sha256_file(path)}
    return receipts


def _stray(name: str, frame: pd.DataFrame, mask: np.ndarray, symbols: set[str]) -> None:
    stray = sorted(set(frame.loc[mask, "symbol"].tolist()) - symbols)
    if stray:
        raise GenerationError(f"{name}: rows for symbols without a bar on the grid: {stray[:10]}")


def _check_inputs(frames: Mapping[str, pd.DataFrame], start_us: int, end_us: int, symbols) -> None:
    """Cross-table checks on the canonical inputs, within the generation's window."""

    known = set(symbols)
    funding = frames["funding"]
    stamps, floors = to_us(funding["funding_time"]), to_us(funding["hour"])
    wrong = floors != stamps - stamps % US_PER_HOUR
    if wrong.any():
        row = int(np.argmax(wrong))
        first = f"{funding['symbol'].iat[row]} at {funding['funding_time'].iat[row]}"
        raise GenerationError(
            f"funding: {int(wrong.sum())} rows have an hour that is not the floor of their "
            f"funding_time, first {first}"
        )
    _stray("funding", funding, (stamps >= start_us) & (stamps < end_us), known)

    membership = frames["membership"]
    weeks = to_us(membership["week"])
    inside = (weeks >= start_us) & (weeks < end_us)
    grid = mondays(
        pd.Timestamp(start_us, unit="us", tz="UTC"), pd.Timestamp(end_us, unit="us", tz="UTC")
    )
    if not np.isin(weeks[inside], grid.asi8).all():
        raise GenerationError("membership: a week is not a Monday 00:00 UTC of the grid")
    _stray("membership", membership, inside, known)
    week_rows = membership[inside]
    expected_rank = week_rows.groupby("week").cumcount().to_numpy() + 1
    if not np.array_equal(week_rows["rank"].to_numpy(), expected_rank):
        raise GenerationError("membership: ranks are not 1..n within each week")
    if week_rows.duplicated(["week", "symbol"]).any():
        raise GenerationError("membership: a symbol appears twice in one week")

    notices = frames["notices"]
    pairs = _pairs(notices)
    minutes = frames["klines_1m_events"]
    orphans = sorted(set(_pairs_list(minutes)) - pairs)
    if orphans:
        raise GenerationError(f"klines_1m_events: windows without a notice: {orphans[:5]}")
    _stray("klines_1m_events", minutes, to_us(minutes["open_time"]) < end_us, known)

    exits = frames["exits"]
    orphans = sorted(set(_pairs_list(exits)) - pairs)
    if orphans:
        raise GenerationError(f"exits: exit quotes without a notice: {orphans[:5]}")
    announced = dict(
        zip(_pairs_list(notices), to_us(notices["announced_at"]).tolist(), strict=True)
    )
    exit_us = to_us(exits["exit_time"])
    for row, pair in enumerate(_pairs_list(exits)):
        if exit_us[row] < announced[pair]:
            raise GenerationError(f"exits: {pair} exits before it was announced")
    fills = _fills(exits, minutes)
    prices = exits["price"].to_numpy(dtype=np.float64)
    opens = minutes["open"].to_numpy(dtype=np.float64)
    for row, pair in enumerate(_pairs_list(exits)):
        fill = int(fills[row])
        if np.isnan(prices[row]):
            if fill >= 0:
                raise GenerationError(
                    f"exits: {pair} has no price, but a traded 1m bar follows its exit time"
                )
        elif fill < 0 or opens[fill] != prices[row]:
            raise GenerationError(
                f"exits: {pair} price {prices[row]!r} is not the open of the first traded 1m bar "
                f"at or after its exit time {exits['exit_time'].iat[row]}"
            )
    _stray("exits", exits, exit_us < end_us, known)

    terminations = frames["terminations"]
    last = to_us(terminations["last_real_bar"])
    if (last % US_PER_HOUR).any():
        raise GenerationError("terminations: a last_real_bar is not a whole hour")
    _stray("terminations", terminations, last < end_us, known)


def _check_real_bars(bars: pd.DataFrame) -> None:
    """Every traded bar must be a real bar: the engine refuses anything else."""

    traded = bars["volume"].to_numpy(dtype=np.float64) > 0
    o, h, low, c = (bars[f].to_numpy(dtype=np.float64) for f in ("open", "high", "low", "close"))
    with np.errstate(invalid="ignore"):
        real = (
            np.isfinite(o)
            & np.isfinite(h)
            & np.isfinite(low)
            & np.isfinite(c)
            & (low > 0)
            & (low <= o)
            & (low <= c)
            & (o <= h)
            & (c <= h)
        )
    bad = traded & ~real
    if bad.any():
        row = int(np.argmax(bad))
        raise GenerationError(
            f"bars_1h: {int(bad.sum())} traded bars are not real bars (finite, positive, "
            f"low <= open, close <= high), first {bars['symbol'].iat[row]} at "
            f"{bars['open_time'].iat[row]}"
        )


def _life_bounds(bars: pd.DataFrame) -> tuple[pd.Index, np.ndarray, np.ndarray]:
    """Each symbol's first bar and last real (traded) bar, in µs. ``bars`` is canonical, so each
    symbol's rows are contiguous and in time order. A symbol that never traded gets the int64
    minimum as its last real bar: every row after its first bar is after its life."""

    opened = to_us(bars["open_time"])
    names = bars["symbol"].to_numpy(dtype=object)
    if not len(names):
        empty = np.zeros(0, dtype=np.int64)
        return pd.Index([], dtype="str"), empty, empty
    starts = np.concatenate([[0], np.flatnonzero(names[1:] != names[:-1]) + 1])
    traded = bars["volume"].to_numpy(dtype=np.float64) > 0
    never = np.iinfo(np.int64).min
    last_real = np.maximum.reduceat(np.where(traded, opened, never), starts)
    return pd.Index(names[starts].tolist(), dtype="str"), opened[starts], last_real


def _outside_lives(
    frame: pd.DataFrame, hours: np.ndarray, lives: tuple[pd.Index, np.ndarray, np.ndarray]
) -> tuple[np.ndarray, np.ndarray]:
    """Masks of the rows whose hour is before their symbol's first bar, and after its last real
    bar. A symbol without bars is in neither: the stray check refuses it."""

    index, first, last_real = lives
    if not len(index):
        return np.zeros(len(frame), dtype=bool), np.zeros(len(frame), dtype=bool)
    codes = index.get_indexer(frame["symbol"])
    known = codes >= 0
    position = np.maximum(codes, 0)
    before = known & (hours < first[position])
    after = known & ~before & (hours > last_real[position])
    return before, after


def _within_lives(
    frames: Mapping[str, pd.DataFrame], start_us: int, end_us: int
) -> tuple[dict[str, pd.DataFrame], dict[str, dict[str, int]]]:
    """Ruling R-SNAPSHOT-PRELAUNCH-FUNDING: ``frames`` without the funding and OI rows outside
    their symbol's life, and how many of the dropped rows fall in the generation's window."""

    lives = _life_bounds(frames["bars_1h"])
    lag_us = POLICY.lifecycle.oi_available_lag_minutes * _US_PER_MINUTE
    out, dropped = dict(frames), {}
    funding = frames["funding"]
    stamps = to_us(funding["funding_time"])
    in_window = (stamps >= start_us) & (stamps < end_us)
    oi = frames["open_interest_1h"]
    oi_hours = to_us(oi["hour"])
    oi_window = (oi_hours >= start_us) & (oi_hours + US_PER_HOUR + lag_us < end_us)
    for name, frame, hours, window in (
        ("funding", funding, stamps - stamps % US_PER_HOUR, in_window),
        ("open_interest_1h", oi, oi_hours, oi_window),
    ):
        before, after = _outside_lives(frame, hours, lives)
        dropped[name] = {
            "before_first_bar": int((before & window).sum()),
            "after_last_real_bar": int((after & window).sum()),
        }
        out[name] = validate_table(name, frame[~(before | after)].reset_index(drop=True))
    return out, dropped


def _generation_panel(frames: Mapping[str, pd.DataFrame], start_us: int, end_us: int) -> _Panel:
    lag_us = POLICY.lifecycle.oi_available_lag_minutes * _US_PER_MINUTE
    frames, dropped = _within_lives(frames, start_us, end_us)
    bars = frames["bars_1h"]
    opened = to_us(bars["open_time"])
    if (opened % US_PER_HOUR).any():
        raise GenerationError("bars_1h: an open_time is not a whole hour")
    inside = (opened >= start_us) & (opened < end_us)
    bars, opened = bars[inside], opened[inside]
    _check_real_bars(bars)
    symbols = sorted(set(bars["symbol"].tolist()))
    missing = sorted(set(BENCHMARKS.values()) - set(symbols))
    if missing:
        raise GenerationError(f"the benchmarks {missing} have no bar on the grid")
    _check_inputs(frames, start_us, end_us, symbols)
    column = {symbol: index for index, symbol in enumerate(symbols)}
    shape = ((end_us - start_us) // US_PER_HOUR, len(symbols))
    rows = (opened - start_us) // US_PER_HOUR
    cols = bars["symbol"].map(column).to_numpy(dtype=np.int64)
    arrays: dict[str, Callable[[], np.ndarray]] = {}
    for field in BAR_FIELDS:
        values = functools.partial(bars[field].to_numpy, dtype=np.float64)
        arrays[f"bars/{field}"] = functools.partial(_scatter, rows, cols, values, shape)
    volume = bars["volume"].to_numpy(dtype=np.float64)
    arrays["traded"] = functools.partial(_traded, rows, cols, volume, shape)

    oi = frames["open_interest_1h"]
    hour, available = to_us(oi["hour"]), to_us(oi["available_time"])
    if (hour % US_PER_HOUR).any():
        raise GenerationError("open_interest_1h: a bucket hour is not a whole hour")
    wrong = available != hour + US_PER_HOUR + lag_us
    if wrong.any():
        row = int(np.argmax(wrong))
        raise GenerationError(
            f"open_interest_1h: {int(wrong.sum())} buckets are not available at hour + 1h + "
            f"{POLICY.lifecycle.oi_available_lag_minutes} min, the rule the store serves them by; "
            f"first {oi['symbol'].iat[row]} at {oi['hour'].iat[row]}"
        )
    keep = (hour >= start_us) & (available < end_us)
    _stray("open_interest_1h", oi, keep, set(symbols))
    oi = oi[keep]
    oi_rows = (to_us(oi["hour"]) - start_us) // US_PER_HOUR
    oi_cols = oi["symbol"].map(column).to_numpy(dtype=np.int64)
    for field in OI_FIELDS:
        values = functools.partial(oi[field].to_numpy, dtype=np.float64)
        arrays[f"oi/{field}"] = functools.partial(_scatter, oi_rows, oi_cols, values, shape)

    tables = {name: frames[name] for name in TIME_COLUMN}
    tables = _restrict(tables, horizon_us=end_us, symbols=set(symbols), start_us=start_us)
    return _Panel(start_us, end_us, symbols, arrays, tables, dropped)


def build_generation(
    canonical_dir: Path,
    out_root: Path,
    *,
    end: pd.Timestamp,
    start: pd.Timestamp | None = None,
) -> str:
    """Freeze the canonical datasets through ``end`` into ``out_root/<generation_id>``; return
    the id. ``start`` (default ``current_windows().warmup_start``) is the grid's first hour."""

    canonical_dir, out_root = Path(canonical_dir), Path(out_root)
    start = _whole_hour(utc(current_windows().warmup_start) if start is None else start, "start")
    end = _whole_hour(end, "end")
    if end <= start:
        raise ValueError(f"end {end} is not after start {start}")
    if out_root.resolve().is_relative_to(canonical_dir.resolve()):
        raise ValueError(
            f"the output root {out_root} is inside the canonical directory {canonical_dir}, "
            "whose every file the generation binds"
        )
    frames = {name: _read_input(canonical_dir, name) for name in CANONICAL_INPUTS}
    from .oi_scope import validate_canonical

    oi_coverage = validate_canonical(canonical_dir, frames, start=start, end=end)
    panel = _generation_panel(frames, instant_us(start), instant_us(end))
    header = {
        "schema": SCHEMA,
        "kind": "generation",
        "parent": None,
        "start": format_time(start),
        "end": format_time(end),
        "cut": None,
        "shape": [(panel.end_us - panel.start_us) // US_PER_HOUR, len(panel.symbols)],
        "benchmarks": dict(BENCHMARKS),
        "oi_available_lag_minutes": POLICY.lifecycle.oi_available_lag_minutes,
        "policy_sha256": policy_sha256(),
        "sources": {
            **_receipts(canonical_dir),
            **_identity_sources(canonical_dir, frames),
            **_inactive_funding_sources(canonical_dir, frames, start=start, end=end),
            **_notice_availability_sources(canonical_dir, frames["notices"]),
            **_unobserved_sources(canonical_dir, frames, start=start, end=end),
        },
        "libraries": _libraries(),
        "dropped": panel.dropped,
    }
    if oi_coverage is not None:
        header["oi_scope"] = oi_coverage
    return _freeze(out_root, panel, header, prefix="")


def freeze_forward(forward_root: Path, out_root: Path, *, end: pd.Timestamp) -> str:
    """Freeze a live (forward) store's data before ``end`` into ``out_root/<generation_id>``;
    return the id. Every coin with a bar before ``end`` is kept, delisted ones included. Rows
    before the live store's end never change, so its writer may commit meanwhile."""

    end = _whole_hour(end, "end")
    store = CausalStore.open(Path(forward_root), verify="appendlog")
    if not store.start < end <= store.end:
        raise ValueError(f"end {end} is outside the live store's hours {store.start}..{store.end}")
    live = store.manifest
    if "oi_scope" in live:
        raise ValueError("freezing a live store with a declared open-interest scope is unsupported")
    start_us, end_us = instant_us(store.start), instant_us(end)
    rows = (end_us - start_us) // US_PER_HOUR
    traded = np.isfinite(store.raw_array("bars/close")[:rows]).any(axis=0)
    # the live store appends a new coin last; a generation is sorted by name
    cols = sorted(np.flatnonzero(traded).tolist(), key=store.symbols.__getitem__)
    symbols = [store.symbols[col] for col in cols]
    # an OI bucket is published 1h + lag after its hour, so the last ones are not known at ``end``
    lag_us = POLICY.lifecycle.oi_available_lag_minutes * _US_PER_MINUTE
    hidden_from = int(np.searchsorted(to_us(store.hours[:rows]), end_us - US_PER_HOUR - lag_us))
    arrays: dict[str, Callable[[], np.ndarray]] = {
        name: functools.partial(_cut_array, store, name, rows, cols)
        for name in ("traded", *(f"bars/{field}" for field in BAR_FIELDS))
    }
    for field in OI_FIELDS:
        arrays[f"oi/{field}"] = functools.partial(
            _cut_oi, store, f"oi/{field}", rows, cols, hidden_from
        )
    tables = _restrict(
        {name: store.raw_table(name) for name in TIME_COLUMN},
        horizon_us=end_us,
        symbols=set(symbols),
        start_us=None,
    )
    contracts = tables["contracts"]
    tables["contracts"] = contracts[contracts["symbol"].isin(symbols)].reset_index(drop=True)
    covering = next(
        entry
        for entry in hashchain.read_chain(Path(forward_root) / APPEND_LOG)
        if pd.Timestamp(entry["end"]) >= end
    )
    header = {
        "schema": SCHEMA,
        "kind": "generation",
        "parent": None,
        "start": format_time(store.start),
        "end": format_time(end),
        "cut": None,
        "shape": [rows, len(symbols)],
        "benchmarks": live["benchmarks"],
        "oi_available_lag_minutes": live["oi_available_lag_minutes"],
        "policy_sha256": live["policy_sha256"],
        "sources": {
            "live_store": {"base_generation": live["base"], "append_log_entry": covering["hash"]},
            **{key: value for key, value in live.items() if key.endswith("_classification")},
        },
        "libraries": _libraries(),
        "dropped": {},  # the append log counts what the live store dropped
    }
    return _freeze(
        Path(out_root), _Panel(start_us, end_us, symbols, arrays, tables), header, prefix=""
    )


def _libraries() -> dict[str, str]:
    """The versions that wrote the files: the Parquet bytes, and so the id, depend on them."""

    return {"numpy": np.__version__, "pandas": pd.__version__, "pyarrow": pyarrow.__version__}


# --------------------------------------------------------------------------------------------------
# the IS mount


def _cut_array(store: CausalStore, name: str, rows: int, cols: list[int], offset: int = 0) -> np.ndarray:
    return np.array(store.raw_array(name)[offset:offset + rows][:, cols], copy=True)


def _cut_oi(store: CausalStore, name: str, rows: int, cols: list[int], hidden_from: int,
            offset: int = 0):
    array = _cut_array(store, name, rows, cols, offset)
    array[hidden_from:] = np.nan  # buckets that become available at or after the cut
    return array


def _mount_panel(
    store: CausalStore, cut: pd.Timestamp, termination_gap_us: int, floor_us: int = 0
) -> _Panel:
    cut_us, store_us = instant_us(cut), instant_us(store.start)
    start_us = max(store_us, floor_us)
    floored = start_us > store_us  # a floor trims the panel's front: V71's earlier seal must hide
    lag_us = POLICY.lifecycle.oi_available_lag_minutes * _US_PER_MINUTE
    tables = {name: store.raw_table(name) for name in MOUNT_TABLES}
    membership, notices = tables["membership"], tables["notices"]
    member_weeks = to_us(membership["week"])
    keep_members = member_weeks < cut_us
    announced = to_us(notices["announced_at"])
    keep_noticed = announced < cut_us
    if floored:
        keep_members &= member_weeks >= start_us
        keep_noticed &= announced >= start_us
    members = set(membership.loc[keep_members, "symbol"].tolist())
    noticed = set(notices.loc[keep_noticed, "symbol"].tolist())
    exposable = members | noticed | set(BENCHMARKS.values())
    symbols = sorted(exposable & set(store.symbols))
    column = {symbol: index for index, symbol in enumerate(store.symbols)}
    cols = [column[symbol] for symbol in symbols]
    offset = (start_us - store_us) // US_PER_HOUR
    rows = (cut_us - start_us) // US_PER_HOUR
    hours = start_us + np.arange(rows, dtype=np.int64) * US_PER_HOUR
    hidden_from = int(np.searchsorted(hours, cut_us - US_PER_HOUR - lag_us, side="left"))
    arrays: dict[str, Callable[[], np.ndarray]] = {}
    for field in BAR_FIELDS:
        arrays[f"bars/{field}"] = functools.partial(
            _cut_array, store, f"bars/{field}", rows, cols, offset
        )
    arrays["traded"] = functools.partial(_cut_array, store, "traded", rows, cols, offset)
    for field in OI_FIELDS:
        arrays[f"oi/{field}"] = functools.partial(
            _cut_oi, store, f"oi/{field}", rows, cols, hidden_from, offset
        )
    tables = _restrict(
        tables,
        horizon_us=cut_us,
        symbols=set(symbols),
        start_us=start_us if floored else None,
        termination_gap_us=termination_gap_us,
    )
    return _Panel(start_us, cut_us, symbols, arrays, tables)


def build_is_mount(
    generation_dir: Path,
    out_root: Path,
    *,
    cut: pd.Timestamp,
    floor: pd.Timestamp | None = None,
    termination_gap: pd.Timedelta = pd.Timedelta(days=TERMINATION_GAP_DAYS),
) -> str:
    """Freeze ``generation_dir`` (a generation, or a mount with a later cut) cut at ``cut`` into
    ``out_root/is-<mount_id>``; return the mount id. The parent is verified first. A no-notice
    termination is kept only if ``last_real_bar + termination_gap < cut``. ``floor`` trims the
    panel's FRONT (V71): tables, bars and lifecycle rows before it do not exist in the mount."""

    cut = _whole_hour(cut, "cut")
    floor_us = 0 if floor is None else instant_us(_whole_hour(pd.Timestamp(floor), "floor"))
    if not isinstance(termination_gap, pd.Timedelta) or termination_gap < pd.Timedelta(0):
        raise ValueError(
            f"termination_gap must be a non-negative Timedelta, got {termination_gap!r}"
        )
    parent = verify_generation(generation_dir)
    store = CausalStore.open(generation_dir, verify=False)
    if not store.start < cut <= store.end:
        raise ValueError(
            f"the cut {cut} must be after the start {store.start} and at or before the parent's "
            f"end {store.end}"
        )
    if floor_us and not instant_us(store.start) < floor_us < instant_us(cut):
        raise ValueError("the floor must sit strictly inside the cut range")
    panel = _mount_panel(store, cut, int(termination_gap.value // 1000), floor_us)
    start = (
        parent["start"] if not floor_us
        else pd.Timestamp(panel.start_us, unit="us").tz_localize("UTC").isoformat()
    )
    header = {
        "schema": SCHEMA,
        "kind": "mount",
        "parent": parent["id"],
        "start": start,
        "end": format_time(cut),
        "cut": format_time(cut),
        "shape": [(panel.end_us - panel.start_us) // US_PER_HOUR, len(panel.symbols)],
        "benchmarks": parent["benchmarks"],
        "oi_available_lag_minutes": parent["oi_available_lag_minutes"],
        "policy_sha256": parent["policy_sha256"],
        "sources": _mount_sources(parent, panel, cut),
        "libraries": _libraries(),
        "dropped": {},  # a mount drops nothing but what its cut hides; its parent's counts stand
    }
    if "oi_scope" in parent:
        from .oi_scope import mount_metadata

        header["oi_scope"] = mount_metadata(parent["oi_scope"], panel.symbols, end=cut)
    return _freeze(Path(out_root), panel, header, prefix=MOUNT_PREFIX)


# --------------------------------------------------------------------------------------------------
# the sealed partition


def build_sealed_partition(
    generation_dir: Path, freeze_record: Path, *, key: bytes | None = None
) -> Path:
    """The full generation's path, once a freeze record that verifies (under ``key``, default
    the organizer's key file) binds it and the policy it was built under; ``SealedAccessError``
    otherwise -- never another exception for a bad record or key."""

    try:
        record = verify_freeze_record(Path(freeze_record), key)
    except (FreezeRecordError, OSError, TypeError, ValueError) as error:
        raise SealedAccessError(
            f"the sealed partition stays closed: no valid freeze record at {freeze_record} "
            f"({type(error).__name__}: {error})"
        ) from error
    manifest = verify_generation(generation_dir)
    if manifest["kind"] != "generation":
        raise SealedAccessError(
            f"{generation_dir} is a {manifest['kind']}, not a full generation: only a generation "
            "holds the sealed partition"
        )
    if manifest["id"] != record.generation_id:
        raise SealedAccessError(
            f"the freeze record binds generation {record.generation_id}, not {manifest['id']}"
        )
    if manifest["policy_sha256"] != record.policy_sha256:
        raise SealedAccessError(
            f"the freeze record binds policy {record.policy_sha256}, but generation "
            f"{manifest['id']} was built under policy {manifest['policy_sha256']}"
        )
    return Path(generation_dir).resolve()


# --------------------------------------------------------------------------------------------------
# writing


def _span(stamps: pd.Series | np.ndarray) -> dict[str, str | None]:
    values = np.asarray(stamps, dtype=np.int64)
    if not values.size:
        return {"min_time": None, "max_time": None}
    first = pd.Timestamp(int(values.min()), unit="us", tz="UTC")
    last = pd.Timestamp(int(values.max()), unit="us", tz="UTC")
    return {"min_time": format_time(first), "max_time": format_time(last)}


def _entry(path: Path) -> dict[str, object]:
    return {"bytes": path.stat().st_size, "sha256": sha256_file(path)}


def _write(directory: Path, panel: _Panel, *, reused_arrays=None) -> dict[str, dict[str, object]]:
    hours = (
        panel.start_us
        + np.arange((panel.end_us - panel.start_us) // US_PER_HOUR, dtype=np.int64) * US_PER_HOUR
    )
    shape = (len(hours), len(panel.symbols))
    files: dict[str, dict[str, object]] = {}
    (directory / "bars").mkdir()
    (directory / "oi").mkdir()
    np.save(directory / "hours.npy", hours, allow_pickle=False)
    files["hours.npy"] = {
        **_entry(directory / "hours.npy"),
        "shape": [len(hours)],
        "dtype": "int64",
        **_span(hours),
    }
    (directory / "symbols.json").write_bytes(canonical_json(list(panel.symbols)))
    files["symbols.json"] = {**_entry(directory / "symbols.json"), "rows": len(panel.symbols)}
    for name, build in panel.arrays.items():
        array = np.ascontiguousarray(build())
        dtype = np.bool_ if name == "traded" else np.float64
        if array.shape != shape or array.dtype != dtype:
            raise GenerationError(f"{name} came out {array.dtype} {array.shape}, not {shape}")
        path = directory / f"{name}.npy"
        source = (reused_arrays or {}).get(name)
        if source is None:
            np.save(path, array, allow_pickle=False)
        else:
            source = Path(source)
            if source.resolve() != source or not source.is_file() or source.stat().st_mode & 0o222:
                raise GenerationError("reused arrays require real immutable source files")
            original = np.load(source, mmap_mode="r", allow_pickle=False)
            if (
                original.shape != array.shape
                or original.dtype != array.dtype
                or not np.array_equal(original, array, equal_nan=True)
            ):
                raise GenerationError("a reused array differs from the new frozen panel")
            os.link(source, path, follow_symlinks=False)
        filled = array.any(axis=1) if array.dtype == np.bool_ else np.isfinite(array).any(axis=1)
        files[f"{name}.npy"] = {
            **_entry(path),
            "shape": list(shape),
            "dtype": str(array.dtype),
            **_span(hours[filled]),
        }
        del array
    for name, table in panel.tables.items():
        path = directory / f"{name}.parquet"
        table.to_parquet(path, index=False, compression="zstd")
        files[f"{name}.parquet"] = {
            **_entry(path),
            "rows": len(table),
            **_span(to_us(table[TIME_COLUMN[name]])),
        }
    return files


def _fsync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _seal(directory: Path) -> None:
    """Flush every file, then files 0444 and directories 0555, deepest first."""

    paths = sorted(directory.rglob("*"), key=lambda path: len(path.parts), reverse=True)
    for path in paths:
        if path.is_file():
            _fsync(path)
            path.chmod(0o444)
    for path in [*(p for p in paths if p.is_dir()), directory]:
        _fsync(path)
        path.chmod(0o555)


def _remove(directory: Path) -> None:
    for path in [directory, *directory.rglob("*")]:
        if path.is_dir() and not path.is_symlink():
            path.chmod(stat.S_IRWXU)
    shutil.rmtree(directory, ignore_errors=True)


def _freeze(out_root: Path, panel: _Panel, header: dict, *, prefix: str, reused_arrays=None) -> str:
    """Write ``panel`` and its manifest under a temporary name, seal it, rename it to
    ``prefix + id``; an existing directory of that id is verified and kept."""

    out_root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".building-", dir=out_root))
    try:
        files = _write(temporary, panel, reused_arrays=reused_arrays)
        body = canonical_json({**header, "files": files})
        (temporary / MANIFEST).write_bytes(body)
        frozen_id = hashlib.sha256(body).hexdigest()
        destination = out_root / f"{prefix}{frozen_id}"
        if not destination.exists():
            _seal(temporary)
            try:
                os.rename(temporary, destination)
            except OSError:
                if not destination.exists():
                    raise
            else:
                _fsync(out_root)
                return frozen_id
        verify_root(destination, expected_id=frozen_id)  # the same content, frozen before
        return frozen_id
    finally:
        if temporary.exists():
            _remove(temporary)


__all__ = [
    "CANONICAL_INPUTS",
    "EXTRA_TABLES",
    "MOUNT_PREFIX",
    "GenerationError",
    "SealedAccessError",
    "build_generation",
    "build_is_mount",
    "build_sealed_partition",
    "freeze_forward",
    "validate_table",
    "verify_generation",
]
