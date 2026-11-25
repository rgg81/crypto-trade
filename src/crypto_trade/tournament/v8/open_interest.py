"""Top-40 V8 open interest: Binance's 5-minute metrics archives as 1h buckets (spec §5 step 7;
Task 10).

**Source.** The verified daily ``metrics`` archives (``ArchiveStore`` kind ``metrics_daily``),
read by ``archives.read_metrics_zip`` as ``create_time``, ``symbol``, ``oi``
(``sum_open_interest``, in contracts) and ``oi_value`` (``sum_open_interest_value``, in USDT). The
data scope is open interest only: the long/short ratios are dropped (the archives have none from
2021-12-30 to 2022-12-14). A blank cell and Binance's ``0E-8`` placeholder are NaN, never 0 (the
CUP-50 cache stored 0).

**Two labels for one reading.** Binance computes its statistics over 5-minute periods and stamps
them two ways:

- the archive's ``create_time`` is a period's **start** in most files: the row stamped T holds the
  taker ratio of ``[T, T + 5 min)`` and the open interest read at the period's end, T + 5 min;
- the API's ``timestamp`` (openInterestHist) is the period's **end**, the moment of the reading,
  and the API serves the row within seconds of it.

So the API row at T + 5 min is the archive row at T. The canonical 5-minute frame keeps the
archive's labels; ``from_api_rows`` and ``from_proxy_frame`` move the API's back by
``API_LABEL_OFFSET``. Some archive files stamp period ends instead: BNXUSDT 2022-06-03 ..
2023-01-29 (mostly 35 to 55 s late), CTKUSDT 2024-03-04 .. 2024-07-14, AIAUSDT 2025-09-18 ..
2025-12-10, and single days such as 2024-04-03. They are read as stamped: a bucket of such a day
ends on the reading at h + 55 min instead of h + 1h (data notes, Task 10). A build counts the
archives by the first slots they hold (``FILE_SHAPES``) and names its ``period_end`` days.

**One row per 5-minute slot** (ruling R-METRICS-DEDUP). A day's file holds that day's slots, and
sometimes also the next day's first one (00:00, at times stamped seconds late). When two
files hold rows in one slot, the row of the file whose date is the slot's own UTC day wins; a slot
only the previous day's file holds is kept. Among the rows of the winning file in one slot, a
reading (an ``oi``) beats a blank, then the later stamp wins: Binance writes off-grid ``0E-8``
rows minutes after real readings (PUMPUSDT and SXPUSDT 2025-04-15). A row outside its file's day
and the next day's first slot is refused.

**Buckets.** Bucket ``h`` is made of the rows stamped in ``[h, h + 1h)``:

- ``oi`` is the last ``oi`` that is not NaN, and ``oi_value`` the last ``oi_value`` that is not
  NaN, each on its own (Binance sometimes blanks only the value);
- ``n_obs`` counts the rows with an ``oi``;
- ``available_time`` is ``h + 1h + POLICY.lifecycle.oi_available_lag_minutes``, exactly what Task
  12's generation requires. A bucket's latest reading is at most at ``h + 1h`` (the archive's
  ``h + 55 min`` row is read then), and the API publishes it within seconds, so the lag is margin.

A bucket whose rows are all blank is kept, NaN with ``n_obs`` 0. An hour without rows has no bucket.
Each symbol is read and bucketed on its own, so a build can spread symbols over worker processes.

**Parity.** ``parity`` compares two 5-minute frames row by row: a row on one side only, or a value
that differs by more than ``PARITY_REL_TOL`` (relative), is a difference; NaN equals NaN.
``api_parity_check`` compares the API, through the local proxy, with the archive over each symbol's
last archived complete days within the API's reach. A difference is reported, never repaired.
"""

from __future__ import annotations

import dataclasses
import math
import multiprocessing
import numbers
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8.acquire.archives import (
    ArchiveKey,
    ArchiveStore,
    epoch_to_utc,
    read_metrics_zip,
)
from crypto_trade.tournament.v8.acquire.proxy import ProxyClient
from crypto_trade.tournament.v8.datasets import SPECS, STRING, TIMESTAMP, validate_frame
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.windows import utc

KIND = "metrics_daily"
FIVE_MINUTE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("create_time", "ts"),
    ("symbol", "str"),
    ("oi", "f8"),
    ("oi_value", "f8"),
)
PARITY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("symbol", "str"),
    ("create_time", "ts"),
    ("issue", "str"),
    ("api_oi", "f8"),
    ("archive_oi", "f8"),
    ("api_oi_value", "f8"),
    ("archive_oi_value", "f8"),
)
# What a parity row says: a row on one side only, or which of the two values differ.
PARITY_ISSUES = ("missing_in_api", "missing_in_archive", "oi", "oi_value", "oi,oi_value")
# Rows a build set aside under R-METRICS-DEDUP, counted over the slots in its window:
# - foreign_dropped: next-day rows dropped for the row of the slot's own day's file;
# - foreign_kept: slots only the previous day's file holds;
# - same_slot_dropped: extra rows of one file in one slot (a reading beats a blank, then the
#   later stamp wins).
COUNTS = ("foreign_dropped", "foreign_kept", "same_slot_dropped")
# The archives of the days a build covers, by the first slots each holds: its own day's 00:00
# and the next day's. ``period_start`` files (00:00 .. 23:55) stamp period starts. ``period_end``
# files stamp period ends: a whole day (00:05 .. the next day's 00:00), or a day cut short (no
# own 00:00 row, its first row in the 00:05 slot, after a file that held this day's 00:00 slot).
# ``both`` and ``neither`` (stubs, listing days, start-stamped days without their 00:00 reading)
# say nothing.
FILE_SHAPES = ("period_start", "period_end", "both", "neither")
_SHAPES = {
    (True, False): "period_start",
    (False, True): "period_end",
    (True, True): "both",
    (False, False): "neither",
}

# A frame in the archive's labels carries ``attrs[LABELS_ATTR] == ARCHIVE_LABELS``
# (``from_api_rows``, ``from_proxy_frame``, ``read_metrics_5m``); ``from_proxy_frame`` refuses it.
LABELS_ATTR = "oi_labels"
ARCHIVE_LABELS = "archive"

# Binance's conventions, not tournament rules (ruling R-DATA-CONSTANTS):
# - the statistics period, the grid every API stamp and nearly every archive stamp lies on;
SLOT = pd.Timedelta(minutes=5)
# - how much later the API stamps a reading than the archive (the period's end, not its start);
API_LABEL_OFFSET = pd.Timedelta(minutes=5)
# - how far back openInterestHist answers: Binance keeps about 30 days; 28 leaves a margin;
API_HISTORY_DAYS = 28
# - parity tolerance: the archive writes 16 decimals and the API 8, a last-bit difference.
PARITY_REL_TOL = 1e-9

_SLOT_US = 300_000_000
_SLOT_MS = 300_000
_HOUR = pd.Timedelta(hours=1)
_DAY = pd.Timedelta(days=1)
_DAY_US = 86_400_000_000
_KIND_DTYPES = {
    "ts": TIMESTAMP,
    "str": STRING,
    "f8": np.dtype(np.float64),
    "i8": np.dtype(np.int64),
}
_PROGRESS_EVERY = 25  # symbols between progress lines


# --------------------------------------------------------------------------------------------------
# 5-minute rows -> 1h buckets


def aggregate_1h(metrics_5m: pd.DataFrame, *, lag_minutes: int) -> pd.DataFrame:
    """Canonical ``open_interest_1h`` buckets of canonical 5-minute rows (see the module docstring).

    ``metrics_5m`` has the ``FIVE_MINUTE_COLUMNS``, in any row order, one row per symbol and
    5-minute slot, with blanks as NaN: a zero, a negative or an infinite value is refused, as is
    a second row in one slot (a late-stamped archive row beside an on-grid API row would count
    13 readings and let the stamps pick the last). Buckets come sorted by ``(symbol, hour)`` and
    validated; they carry no ``attrs``.
    """

    lag = _lag(lag_minutes)
    frame = _five_minute(metrics_5m, "metrics_5m")
    if frame.empty:
        return validate_frame("open_interest_1h", _empty(SPECS["open_interest_1h"].columns))
    codes, _ = pd.factorize(frame["symbol"], sort=True)
    stamps = _micros(frame["create_time"])
    slot = stamps - stamps % _SLOT_US
    shared = (codes[1:] == codes[:-1]) & (slot[1:] == slot[:-1])
    if shared.any():
        row = int(np.argmax(shared)) + 1
        raise ValueError(
            f"metrics_5m: {frame['symbol'].iat[row]} has more than one row in the 5-minute slot "
            f"of {frame['create_time'].iat[row]}"
        )
    hour = frame["create_time"].dt.floor("h")
    hour_us = _micros(hour)
    new = np.ones(len(frame), dtype=bool)
    new[1:] = (codes[1:] != codes[:-1]) | (hour_us[1:] != hour_us[:-1])
    starts = np.flatnonzero(new)
    present = ~np.isnan(frame["oi"].to_numpy(dtype=np.float64))
    starts_hour = hour.iloc[starts].reset_index(drop=True)
    out = pd.DataFrame(
        {
            "hour": starts_hour,
            "symbol": frame["symbol"].iloc[starts].reset_index(drop=True),
            "oi": _last_present(frame["oi"].to_numpy(dtype=np.float64), starts),
            "oi_value": _last_present(frame["oi_value"].to_numpy(dtype=np.float64), starts),
            "n_obs": np.add.reduceat(present.astype(np.int64), starts),
            "available_time": starts_hour + _HOUR + pd.Timedelta(minutes=lag),
        }
    )
    # Defensive: pandas writes attrs into the Parquet metadata, so a tag would change the bytes.
    out.attrs = {}
    return validate_frame("open_interest_1h", out)


def _last_present(values: np.ndarray, starts: np.ndarray) -> np.ndarray:
    """Per group (rows ``starts[i]`` up to the next start), the last value that is not NaN."""

    position = np.where(np.isnan(values), -1, np.arange(len(values)))
    last = np.maximum.reduceat(position, starts)
    return np.where(last >= 0, values[np.maximum(last, 0)], np.nan)


def _lag(lag_minutes: object) -> int:
    if isinstance(lag_minutes, bool) or not isinstance(lag_minutes, numbers.Integral):
        raise TypeError(f"lag_minutes must be whole minutes, not {lag_minutes!r}")
    if lag_minutes < 0:
        raise ValueError(f"lag_minutes must be 0 or more, not {lag_minutes}")
    return int(lag_minutes)


# --------------------------------------------------------------------------------------------------
# the API's rows


def from_api_rows(rows: Sequence[Mapping[str, Any]], symbol: str) -> pd.DataFrame:
    """openInterestHist rows (``period=5m``, Binance's JSON objects) of ``symbol`` as canonical
    5-minute rows, each stamped as the archive stamps it: ``timestamp - API_LABEL_OFFSET``.

    ``oi`` and ``oi_value`` are ``sumOpenInterest`` and ``sumOpenInterestValue``; a missing, blank
    or zero value is NaN. A repeated row is kept once, a conflicting one refused. A row for another
    symbol, a timestamp that is not whole milliseconds on the 5-minute grid, or a value that is
    negative, infinite or not a number raises ``ValueError``.
    """

    _require_symbol(symbol)
    stamps: list[int] = []
    ois: list[float] = []
    values: list[float] = []
    for index, row in enumerate(rows):
        where = f"openInterestHist row {index}"
        if not isinstance(row, Mapping):
            raise ValueError(f"{where} is not an object: {row!r}")
        named = row.get("symbol", symbol)
        if named != symbol:
            raise ValueError(f"{where} is for {named!r}, not {symbol}")
        stamp = row.get("timestamp")
        if isinstance(stamp, bool) or not isinstance(stamp, int):
            raise ValueError(f"{where}: timestamp {stamp!r} is not whole milliseconds")
        if stamp % _SLOT_MS:
            raise ValueError(f"{where}: timestamp {stamp} is not on the 5-minute grid")
        stamps.append(stamp)
        ois.append(_reading(row.get("sumOpenInterest"), "sumOpenInterest", where))
        values.append(_reading(row.get("sumOpenInterestValue"), "sumOpenInterestValue", where))
    stamped = epoch_to_utc(np.asarray(stamps, dtype=np.int64)) if stamps else _no_times()
    frame = pd.DataFrame(
        {
            "create_time": stamped - API_LABEL_OFFSET,
            "symbol": pd.array([symbol] * len(stamps), dtype=STRING),
            "oi": np.asarray(ois, dtype=np.float64),
            "oi_value": np.asarray(values, dtype=np.float64),
        }
    )
    return _archive_labels(
        _five_minute(frame.drop_duplicates(ignore_index=True), "openInterestHist rows")
    )


def from_proxy_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """``ProxyClient.open_interest_hist``'s frame (``period="5m"``) as canonical 5-minute rows.

    The client keeps Binance's stamp, the end of each period, in its ``create_time`` column; this
    moves it back by ``API_LABEL_OFFSET`` to the archive's label, and reads a zero as NaN (Binance's
    placeholder for a reading it lacks). Exactly one conversion is right:

    - **None** (the client's rows bucketed as they come): every bucket ends on the reading at
      h + 55 min, five minutes stale. Nothing leaks, but the parity fails on every row.
    - **Two** (a frame already in archive labels converted again): every reading moves five
      minutes earlier, so the reading at h + 1h + 5 min lands in bucket h, after the bucket's
      event time h + 1h. That is look-ahead (inside the 10-minute lag, so never served before
      it was published, but wrong).

    So the result is tagged ``attrs[LABELS_ATTR] == ARCHIVE_LABELS``, as are ``from_api_rows``'
    and ``read_metrics_5m``'s, and a tagged frame is refused here. The tag survives pandas' row
    selections, sorts, merges and Parquet; a ``concat`` with an untagged frame drops it, so a
    live append must convert the client's rows before concatenating them with stored ones.
    """

    _columns(frame, "the proxy's frame")
    if frame.attrs.get(LABELS_ATTR) == ARCHIVE_LABELS:
        raise ValueError(
            "the frame is already in the archive's labels; converting it again would move every "
            "reading 5 minutes earlier, into the bucket before its own"
        )
    stamps = frame["create_time"]
    if isinstance(stamps.dtype, pd.DatetimeTZDtype) and (_micros(stamps) % _SLOT_US).any():
        raise ValueError("the proxy's frame has a stamp off the 5-minute grid: not period=5m")
    restamped = frame.assign(
        create_time=stamps - API_LABEL_OFFSET,
        oi=_zero_as_nan(frame["oi"]),
        oi_value=_zero_as_nan(frame["oi_value"]),
    )
    return _archive_labels(_five_minute(restamped, "the proxy's frame"))


def _archive_labels(frame: pd.DataFrame) -> pd.DataFrame:
    """``frame`` (a new object, never a caller's) tagged as being in the archive's labels."""

    frame.attrs[LABELS_ATTR] = ARCHIVE_LABELS
    return frame


def _reading(value: object, field: str, where: str) -> float:
    if value is None or (isinstance(value, str) and not value.strip()):
        return math.nan
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise ValueError(f"{where}: {field} {value!r} is not a number")
    try:
        number = float(value)
    except ValueError:
        raise ValueError(f"{where}: {field} {value!r} is not a number") from None
    if not math.isfinite(number):
        raise ValueError(f"{where}: {field} {value!r} is not finite")
    if number < 0:
        raise ValueError(f"{where}: a negative {field} {value!r}")
    return math.nan if number == 0 else number


def _zero_as_nan(values: pd.Series) -> np.ndarray:
    array = values.to_numpy(dtype=np.float64, copy=True)
    array[array == 0] = np.nan
    return array


# --------------------------------------------------------------------------------------------------
# parity


def parity(
    api_5m: pd.DataFrame, archive_5m: pd.DataFrame, *, rel_tol: float = PARITY_REL_TOL
) -> pd.DataFrame:
    """The rows on which two canonical 5-minute frames differ; empty means they agree.

    Rows are matched on ``(symbol, create_time)``; pass two frames over the same window. A row on
    one side only is ``missing_in_archive`` or ``missing_in_api``; a matched row whose ``oi`` or
    ``oi_value`` differ by more than ``rel_tol`` of the larger is ``oi``, ``oi_value`` or
    ``oi,oi_value``. NaN equals NaN. Columns are ``PARITY_COLUMNS``, sorted by symbol and time.
    """

    if not (isinstance(rel_tol, numbers.Real) and math.isfinite(rel_tol) and rel_tol >= 0):
        raise ValueError(f"rel_tol must be a finite number >= 0, not {rel_tol!r}")
    api = _five_minute(api_5m, "api_5m")
    archive = _five_minute(archive_5m, "archive_5m")
    merged = api.merge(
        archive,
        on=["symbol", "create_time"],
        how="outer",
        suffixes=("_api", "_archive"),
        indicator=True,
        sort=True,
    )
    side = merged["_merge"].astype(str).to_numpy()
    both = side == "both"
    oi = both & ~_same(merged["oi_api"], merged["oi_archive"], rel_tol)
    value = both & ~_same(merged["oi_value_api"], merged["oi_value_archive"], rel_tol)
    issue = np.full(len(merged), "", dtype=object)
    issue[side == "left_only"] = "missing_in_archive"
    issue[side == "right_only"] = "missing_in_api"
    issue[oi & ~value] = "oi"
    issue[~oi & value] = "oi_value"
    issue[oi & value] = "oi,oi_value"
    rows = merged[issue != ""]
    out = pd.DataFrame(
        {
            "symbol": rows["symbol"].astype(STRING),
            "create_time": rows["create_time"],
            "issue": pd.array(issue[issue != ""].tolist(), dtype=STRING),
            "api_oi": rows["oi_api"].to_numpy(dtype=np.float64),
            "archive_oi": rows["oi_archive"].to_numpy(dtype=np.float64),
            "api_oi_value": rows["oi_value_api"].to_numpy(dtype=np.float64),
            "archive_oi_value": rows["oi_value_archive"].to_numpy(dtype=np.float64),
        }
    )
    return out.reset_index(drop=True)


def _same(left: pd.Series, right: pd.Series, rel_tol: float) -> np.ndarray:
    """Element-wise: both NaN, or within ``rel_tol`` of the larger magnitude."""

    a = left.to_numpy(dtype=np.float64)
    b = right.to_numpy(dtype=np.float64)
    with np.errstate(invalid="ignore"):
        close = np.abs(a - b) <= rel_tol * np.maximum(np.abs(a), np.abs(b))
    return (np.isnan(a) & np.isnan(b)) | close


# --------------------------------------------------------------------------------------------------
# archives -> canonical 5-minute rows and buckets


@dataclasses.dataclass(frozen=True, eq=False)
class OpenInterestBuild:
    frame: pd.DataFrame  # open_interest_1h, validated
    archives: int  # verified daily archives read
    counts: dict[str, int]  # COUNTS over every symbol, for the slots in the window
    files: dict[str, int]  # FILE_SHAPES of the archives of the days the window covers
    period_end_days: dict[str, list[str]]  # per symbol, the days whose archive is period_end
    by_symbol: dict[str, dict[str, int]]  # per symbol with archives: archives, COUNTS, FILE_SHAPES


@dataclasses.dataclass(frozen=True)
class _Task:
    symbol: str
    archives: tuple[tuple[str, str], ...]  # (day, path) of each verified archive, by day
    lo_us: int
    hi_us: int
    lag_minutes: int


def build_open_interest(
    store: ArchiveStore,
    symbols: Sequence[str],
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    workers: int = 1,
    log: Callable[[str], None] | None = None,
) -> pd.DataFrame:
    """Canonical ``open_interest_1h`` buckets of ``symbols`` with ``start <= hour < end``, from
    the verified daily metrics archives (``assemble_open_interest`` with the counts)."""

    return assemble_open_interest(
        store, symbols, start=start, end=end, workers=workers, log=log
    ).frame


def assemble_open_interest(
    store: ArchiveStore,
    symbols: Sequence[str],
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    workers: int = 1,
    log: Callable[[str], None] | None = None,
) -> OpenInterestBuild:
    """The buckets of ``build_open_interest``, with what was read and set aside.

    ``start`` and ``end`` must lie on whole UTC hours. Each symbol reads its verified archives of
    the days the window touches, plus the day before (its file may hold the window's first slot),
    so any window gives exactly the full build's rows. ``workers`` > 1 reads symbols in that many
    spawned processes, with the same result; spawning needs a ``__main__`` that is a file (a
    script, pytest), not code piped to ``python -``. The lag is
    ``POLICY.lifecycle.oi_available_lag_minutes``.
    """

    say = log or _quiet
    lo, hi = _bounds(start, end)
    ordered = _symbols(symbols)
    count = _workers(workers)
    tasks = [task for task in _plan(store, ordered, lo, hi) if task.archives]
    archives = sum(len(task.archives) for task in tasks)
    say(
        f"oi: buckets [{lo}, {hi}): {archives} verified archives of {len(tasks)} of "
        f"{len(ordered)} symbols, {count} worker(s)"
    )
    frames: list[pd.DataFrame] = []
    totals = dict.fromkeys(COUNTS, 0)
    files = dict.fromkeys(FILE_SHAPES, 0)
    period_end_days: dict[str, list[str]] = {}
    by_symbol: dict[str, dict[str, int]] = {}
    done = 0
    for task, (frame, counts, shapes, ends) in zip(tasks, _execute(tasks, count), strict=True):
        if not frame.empty:
            frames.append(frame)
        by_symbol[task.symbol] = {"archives": len(task.archives), **counts, **shapes}
        for name in COUNTS:
            totals[name] += counts[name]
        for name in FILE_SHAPES:
            files[name] += shapes[name]
        if ends:
            period_end_days[task.symbol] = ends
        done += 1
        if done % _PROGRESS_EVERY == 0 or done == len(tasks):
            say(f"oi: {done}/{len(tasks)} symbols bucketed")
    frame = (
        pd.concat(frames, ignore_index=True)
        if frames
        else _empty(SPECS["open_interest_1h"].columns)
    )
    frame = validate_frame("open_interest_1h", frame)
    say(
        f"oi: {len(frame)} buckets of {frame['symbol'].nunique()} symbols; "
        + ", ".join(f"{name} {totals[name]}" for name in COUNTS)
        + "; archives "
        + ", ".join(f"{name} {files[name]}" for name in FILE_SHAPES)
    )
    return OpenInterestBuild(
        frame=frame,
        archives=archives,
        counts=totals,
        files=files,
        period_end_days=period_end_days,
        by_symbol=by_symbol,
    )


def read_metrics_5m(
    store: ArchiveStore, symbols: Sequence[str], *, start: pd.Timestamp, end: pd.Timestamp
) -> pd.DataFrame:
    """The canonical 5-minute rows of ``symbols`` stamped in ``[start, end)`` (whole UTC hours),
    one per slot (R-METRICS-DEDUP), sorted by symbol and time: what the buckets are made of."""

    lo, hi = _bounds(start, end)
    frames = [
        rows
        for task in _plan(store, _symbols(symbols), lo, hi)
        if not (rows := _symbol_rows(task)[0]).empty
    ]
    if not frames:
        return _archive_labels(_empty(FIVE_MINUTE_COLUMNS))
    return _archive_labels(_five_minute(pd.concat(frames, ignore_index=True), "metrics"))


def _plan(
    store: ArchiveStore, symbols: Sequence[str], lo: pd.Timestamp, hi: pd.Timestamp
) -> list[_Task]:
    days = _file_days(lo, hi)
    lag = POLICY.lifecycle.oi_available_lag_minutes
    tasks = []
    for symbol in symbols:
        held = []
        for day in days:
            key = ArchiveKey(KIND, symbol, day)
            if store.status(key) == "ok":
                held.append((day, str(store.path(key))))
        tasks.append(_Task(symbol, tuple(held), _us(lo), _us(hi), lag))
    return tasks


# A task's buckets, COUNTS, FILE_SHAPES and its period_end days.
_TaskResult = tuple[pd.DataFrame, dict[str, int], dict[str, int], list[str]]


def _execute(tasks: Sequence[_Task], workers: int) -> Iterable[_TaskResult]:
    """Each task's result, in task order."""

    if workers == 1 or len(tasks) <= 1:
        return map(_bucket_task, tasks)
    return _pooled(tasks, workers)


def _pooled(tasks: Sequence[_Task], workers: int) -> Iterable[_TaskResult]:
    # "spawn": a fresh interpreter per worker, never a fork of a process that may hold threads.
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=min(workers, len(tasks)), mp_context=context) as pool:
        yield from pool.map(_bucket_task, tasks)


def _bucket_task(task: _Task) -> _TaskResult:
    rows, counts, shapes, ends = _symbol_rows(task)
    return aggregate_1h(rows, lag_minutes=task.lag_minutes), counts, shapes, ends


def _symbol_rows(task: _Task) -> tuple[pd.DataFrame, dict[str, int], dict[str, int], list[str]]:
    """One symbol's canonical 5-minute rows in the task's window, its COUNTS, the FILE_SHAPES of
    its archives of the days the window covers, and which of those days are ``period_end``."""

    counts = dict.fromkeys(COUNTS, 0)
    shapes = dict.fromkeys(FILE_SHAPES, 0)
    ends: list[str] = []
    parts: list[pd.DataFrame] = []
    owners: list[np.ndarray] = []
    tail_day = None  # the day whose 00:00 slot the previous file held
    for day, path in task.archives:
        key = f"{KIND}/{task.symbol}/{day}"
        try:
            frame = read_metrics_zip(Path(path), task.symbol)
        except ValueError as error:
            raise ValueError(f"{key}: {error}") from error
        stamps = _micros(frame["create_time"])
        first = _us(utc(day))
        outside = (stamps < first) | (stamps >= first + _DAY_US + _SLOT_US)
        if outside.any():
            raise ValueError(
                f"{key}: a row stamped {frame['create_time'].iat[int(np.argmax(outside))]} lies "
                "outside the file's day and the next day's first 5-minute slot"
            )
        holds_own = bool((stamps < first + _SLOT_US).any())
        holds_next = bool((stamps >= first + _DAY_US).any())
        if first < task.hi_us and first + _DAY_US > task.lo_us:  # a day the window covers
            shape = _SHAPES[holds_own, holds_next]
            cut_short = (
                shape == "neither"
                and tail_day == first
                and len(stamps) > 0
                and first + _SLOT_US <= stamps.min() < first + 2 * _SLOT_US
            )
            if cut_short:
                shape = "period_end"
            shapes[shape] += 1
            if shape == "period_end":
                ends.append(day)
        tail_day = first + _DAY_US if holds_next else None
        parts.append(frame)
        owners.append(np.full(len(frame), first, dtype=np.int64))
    if not parts:
        return _empty(FIVE_MINUTE_COLUMNS), counts, shapes, ends
    rows = pd.concat(parts, ignore_index=True)
    stamps = _micros(rows["create_time"])
    slot = stamps - stamps % _SLOT_US
    own = (slot - slot % _DAY_US) == np.concatenate(owners)
    # Within a slot: foreign rows first, then blanks before readings, then by stamp, then by file
    # order; the last one stands. So the own day's file wins (R-METRICS-DEDUP), and within it a
    # blank (Binance's off-grid 0E-8 rows, PUMPUSDT and SXPUSDT 2025-04-15) never displaces a
    # reading of its slot.
    reading = ~np.isnan(rows["oi"].to_numpy(dtype=np.float64))
    order = np.lexsort((np.arange(len(rows)), stamps, reading, own, slot))
    sorted_slot = slot[order]
    first_of = np.ones(len(order), dtype=bool)
    first_of[1:] = sorted_slot[1:] != sorted_slot[:-1]
    starts = np.flatnonzero(first_of)
    stops = np.append(starts[1:], len(order))
    held = stops - starts
    owned = np.add.reduceat(own[order].astype(np.int64), starts)
    inside = (sorted_slot[starts] >= task.lo_us) & (sorted_slot[starts] < task.hi_us)
    counts["foreign_dropped"] = int((held - owned)[inside & (owned > 0)].sum())
    counts["foreign_kept"] = int((inside & (owned == 0)).sum())
    counts["same_slot_dropped"] = int(np.where(owned > 0, owned - 1, held - 1)[inside].sum())
    kept = order[stops - 1][inside]
    return _five_minute(rows.iloc[kept].reset_index(drop=True), "metrics"), counts, shapes, ends


# --------------------------------------------------------------------------------------------------
# the API parity check


@dataclasses.dataclass(frozen=True, eq=False)
class ParityCheck:
    differences: pd.DataFrame  # parity() rows of every symbol compared, symbol by symbol
    receipt: dict[str, Any]  # what was compared, per symbol, and the verdict

    @property
    def passed(self) -> bool:
        return bool(self.receipt["passed"])


def parity_days(store: ArchiveStore, symbol: str, *, days: int, end: pd.Timestamp) -> list[str]:
    """Up to ``days`` UTC days, ascending: the last ones before ``end`` that are over and have a
    verified archive of ``symbol``, among the ``API_HISTORY_DAYS`` days before ``end``'s day."""

    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise ValueError(f"days must be a whole number >= 1, not {days!r}")
    stop = utc(end)
    last = (stop - _DAY).floor("D")
    reach = stop.floor("D") - pd.Timedelta(days=API_HISTORY_DAYS)
    chosen: list[str] = []
    day = last
    while day >= reach and len(chosen) < days:
        period = day.strftime("%Y-%m-%d")
        if store.status(ArchiveKey(KIND, symbol, period)) == "ok":
            chosen.append(period)
        day -= _DAY
    return sorted(chosen)


def api_parity_check(
    store: ArchiveStore,
    proxy: ProxyClient,
    symbols: Sequence[str],
    *,
    days: int,
    end: pd.Timestamp,
    log: Callable[[str], None] | None = None,
) -> ParityCheck:
    """Compare openInterestHist, read through ``proxy``, with the archive, symbol by symbol, over
    each one's ``parity_days`` (a symbol without one is skipped and named in the receipt).

    Both sides keep only the rows of those days, so a day missing from the archive is no
    difference. The 5-minute rows are compared with ``parity``, and the buckets each side would
    give with ``aggregate_1h``. The check passes only with full coverage, every requested symbol
    compared over exactly ``days`` days, and nothing differing; the receipt's ``coverage`` names
    the symbols skipped or short. ``ProxyUnavailableError`` and ``ProxyResponseError`` propagate.
    """

    say = log or _quiet
    lag = POLICY.lifecycle.oi_available_lag_minutes
    receipt: dict[str, Any] = {
        "end": utc(end).isoformat(),
        "days": days,
        "rel_tol": PARITY_REL_TOL,
        "api_label_offset_minutes": int(API_LABEL_OFFSET // pd.Timedelta(minutes=1)),
        "symbols": {},
    }
    found: list[pd.DataFrame] = []
    bucket_differences = 0
    skipped: list[str] = []
    short: dict[str, int] = {}
    requested = _symbols(symbols)
    for symbol in requested:
        chosen = parity_days(store, symbol, days=days, end=end)
        if not chosen:
            skipped.append(symbol)
            receipt["symbols"][symbol] = {"skipped": "no archived day in the API's reach"}
            say(f"parity {symbol}: skipped, no archived day in the API's reach")
            continue
        if len(chosen) < days:
            short[symbol] = len(chosen)
        first, stop = utc(chosen[0]), utc(chosen[-1]) + _DAY
        archive = _on_days(read_metrics_5m(store, [symbol], start=first, end=stop), chosen)
        raw = proxy.open_interest_hist(
            symbol, start=first + API_LABEL_OFFSET, end=stop + API_LABEL_OFFSET
        )
        api = _on_days(from_proxy_frame(raw), chosen)
        differences = parity(api, archive)
        compared, differing = _bucket_parity(
            aggregate_1h(api, lag_minutes=lag), aggregate_1h(archive, lag_minutes=lag)
        )
        bucket_differences += differing
        found.append(differences)
        receipt["symbols"][symbol] = {
            "days": chosen,
            "rows": {"api": len(api), "archive": len(archive)},
            "buckets": {"compared": compared, "differing": differing},
            "differences": len(differences),
            "by_issue": _histogram(differences["issue"]),
        }
        say(
            f"parity {symbol}: {chosen[0]} .. {chosen[-1]} ({len(chosen)} days), {len(api)} API "
            f"rows vs {len(archive)} archive rows: {len(differences)} differences; "
            f"{differing} of {compared} buckets differ"
        )
    differences = pd.concat(found, ignore_index=True) if found else _empty(PARITY_COLUMNS)
    compared_symbols = len(found)
    receipt["compared_symbols"] = compared_symbols
    receipt["differences"] = len(differences)
    receipt["bucket_differences"] = bucket_differences
    receipt["by_issue"] = _histogram(differences["issue"])
    complete = bool(requested) and not skipped and not short
    receipt["coverage"] = {
        "required_days": days,
        "complete": complete,
        "short": short,
        "skipped": skipped,
    }
    if not complete:
        say(
            f"parity coverage incomplete: {len(requested)} symbols requested over {days} days; "
            f"skipped {skipped}; short {short}"
        )
    receipt["passed"] = complete and len(differences) == 0 and bucket_differences == 0
    return ParityCheck(differences=differences, receipt=receipt)


def _on_days(frame: pd.DataFrame, days: Sequence[str]) -> pd.DataFrame:
    keep = frame["create_time"].dt.strftime("%Y-%m-%d").isin(set(days)).to_numpy(dtype=bool)
    return frame[keep].reset_index(drop=True)


def _bucket_parity(api: pd.DataFrame, archive: pd.DataFrame) -> tuple[int, int]:
    """How many buckets either side has, and in how many the two differ (one side only, a value
    beyond the tolerance, or the count of readings)."""

    merged = api.merge(
        archive, on=["symbol", "hour"], how="outer", suffixes=("_api", "_archive"), indicator=True
    )
    both = (merged["_merge"] == "both").to_numpy(dtype=bool)
    same = (
        both
        & _same(merged["oi_api"], merged["oi_archive"], PARITY_REL_TOL)
        & _same(merged["oi_value_api"], merged["oi_value_archive"], PARITY_REL_TOL)
        & (merged["n_obs_api"].to_numpy() == merged["n_obs_archive"].to_numpy())
    )
    return len(merged), int((~same).sum())


def _histogram(values: pd.Series) -> dict[str, int]:
    return {str(k): int(v) for k, v in values.value_counts().sort_index().items()}


# --------------------------------------------------------------------------------------------------
# the archive listing


def listing_census(
    listing: Mapping[str, Any],
    store: ArchiveStore,
    symbols: Sequence[str],
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> dict[str, Any]:
    """Which listed archives of ``symbols`` the window's days need but the store does not hold.

    ``listing`` is the acquire CLI's ``metrics_daily/listing.json``: per symbol the ``first`` and
    ``last`` listed day and the ``gaps`` (runs of days without an archive) between them. Returns
    the number of listed archives in the window's days, the keys not stored (``ok``), and the
    symbols the listing does not name.
    """

    lo, hi = _bounds(start, end)
    window = set(_file_days(lo, hi)[1:])  # the days the buckets themselves lie on
    entries = listing.get("symbols", {})
    listed = 0
    not_stored: list[str] = []
    unnamed: list[str] = []
    for symbol in _symbols(symbols):
        entry = entries.get(symbol)
        if entry is None:
            unnamed.append(symbol)
            continue
        if not entry.get("first"):
            continue
        days = set(_day_range(entry["first"], entry["last"]))
        for gap_first, gap_last in entry.get("gaps", []):
            days -= set(_day_range(gap_first, gap_last))
        for day in sorted(days & window):
            listed += 1
            key = ArchiveKey(KIND, symbol, day)
            if store.status(key) != "ok":
                not_stored.append(str(key))
    return {"listed_in_window": listed, "not_stored": not_stored, "symbols_not_listed": unnamed}


def _day_range(first: str, last: str) -> list[str]:
    return [day.strftime("%Y-%m-%d") for day in pd.date_range(first, last, freq="D")]


# --------------------------------------------------------------------------------------------------
# shared helpers


def _five_minute(frame: pd.DataFrame, what: str) -> pd.DataFrame:
    """``frame`` as canonical 5-minute rows, sorted by symbol and time; else ValueError."""

    _columns(frame, what)
    problems = [
        f"{column} is {frame[column].dtype}, needs {_KIND_DTYPES[kind]}"
        for column, kind in FIVE_MINUTE_COLUMNS
        if not _dtype_ok(frame[column].dtype, kind)
    ]
    if problems:
        raise ValueError(f"{what}: non-canonical dtypes: {'; '.join(problems)}")
    if frame["create_time"].isna().any() or frame["symbol"].isna().any():
        raise ValueError(f"{what}: a null create_time or symbol")
    for column in ("oi", "oi_value"):
        values = frame[column].to_numpy(dtype=np.float64)
        if np.isinf(values).any():
            raise ValueError(f"{what}: an infinite {column}")
        with np.errstate(invalid="ignore"):
            if (values < 0).any():
                raise ValueError(f"{what}: a negative {column}")
            if (values == 0).any():
                raise ValueError(
                    f"{what}: a zero {column}; a missing reading is NaN, never 0 (Binance writes "
                    "0E-8 for one)"
                )
    ordered = frame.sort_values(["symbol", "create_time"], kind="stable", ignore_index=True)
    repeated = ordered.duplicated(["symbol", "create_time"]).to_numpy(dtype=bool)
    if repeated.any():
        row = int(np.argmax(repeated))
        raise ValueError(
            f"{what}: {ordered['symbol'].iat[row]} has {ordered['create_time'].iat[row]} twice"
        )
    return ordered


def _columns(frame: object, what: str) -> None:
    if not isinstance(frame, pd.DataFrame):
        raise TypeError(f"{what}: expected a DataFrame, got {type(frame).__name__}")
    expected = [column for column, _ in FIVE_MINUTE_COLUMNS]
    if list(frame.columns) != expected:
        raise ValueError(f"{what}: columns {list(frame.columns)} are not {expected}")


def _dtype_ok(dtype: object, kind: str) -> bool:
    if kind == "ts":
        return isinstance(dtype, pd.DatetimeTZDtype) and dtype == TIMESTAMP
    if kind == "str":
        return isinstance(dtype, pd.StringDtype) and dtype == STRING
    return isinstance(dtype, np.dtype) and dtype == _KIND_DTYPES[kind]


def _empty(columns: Sequence[tuple[str, str]]) -> pd.DataFrame:
    """An empty frame with canonical dtypes for ``(column, kind)`` pairs."""

    data: dict[str, object] = {}
    for column, kind in columns:
        if kind == "ts":
            data[column] = _no_times()
        elif kind == "str":
            data[column] = pd.array([], dtype=STRING)
        else:
            data[column] = np.array([], dtype=_KIND_DTYPES[kind])
    return pd.DataFrame(data)


def _no_times() -> pd.DatetimeIndex:
    return pd.DatetimeIndex([], dtype=TIMESTAMP)


def _require_symbol(symbol: object) -> None:
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError(f"symbol must be a non-empty string, not {symbol!r}")


def _symbols(symbols: Sequence[str]) -> list[str]:
    if isinstance(symbols, str):
        raise TypeError("symbols must be a sequence of symbols, not one string")
    return sorted(dict.fromkeys(str(symbol) for symbol in symbols))


def _workers(workers: object) -> int:
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ValueError(f"workers must be a whole number >= 1, not {workers!r}")
    return workers


def _bounds(start: pd.Timestamp, end: pd.Timestamp) -> tuple[pd.Timestamp, pd.Timestamp]:
    lo, hi = _hour_bound(start, "start"), _hour_bound(end, "end")
    if hi <= lo:
        raise ValueError(f"end {hi} is not after start {lo}")
    return lo, hi


def _hour_bound(value: str | pd.Timestamp, name: str) -> pd.Timestamp:
    stamp = utc(value)
    if stamp != stamp.floor("h"):
        raise ValueError(f"{name} {stamp} is not on a whole UTC hour")
    return stamp


def _file_days(lo: pd.Timestamp, hi: pd.Timestamp) -> list[str]:
    """The day before ``lo``'s, then every day ``[lo, hi)`` touches: the files to read."""

    first = lo.floor("D") - _DAY
    last = (hi - pd.Timedelta(microseconds=1)).floor("D")
    return [day.strftime("%Y-%m-%d") for day in pd.date_range(first, last, freq="D")]


def _micros(values: pd.Series | pd.DatetimeIndex) -> np.ndarray:
    """Tz-aware UTC instants as int64 µs since the epoch."""

    return pd.DatetimeIndex(values).as_unit("us").asi8


def _us(stamp: pd.Timestamp) -> int:
    return int(utc(stamp).value // 1_000)


def _quiet(message: str) -> None:
    del message
