# Forked from src/crypto_trade/tournament/v6/desk/ledger.py @ 0490bfd7 (a composite key instead of
# one column; the comparison is pure (``merge_rows``: the desk commits through its own
# checkpoint, desk/records.py) and the write atomic -- a temporary file, an fsync, a rename and a
# directory fsync; values are compared exactly, never to a tolerance, and ``available_time`` --
# when the row was written -- is never compared; the columns must be the ledger's own;
# ``ledger_digest`` binds a ledger's rows into the desk's checkpoint).
"""Append-invariant ledgers: a row is written once and never revised (spec §10; Task 34).

Six months of forward paper produces exactly one thing -- an unedited record. Everything else about
these desks is reconstructible; the record is not. So the ledger's only real job is to make a
rewrite *fail* rather than succeed quietly.

:func:`merge_rows` compares every overlapping row (same key) of a ledger and the rows to add, field
by field. If a value that was written before comes back different, it raises
:class:`AppendInvarianceError` naming the key, the column and both values, and nothing is written.
That is deliberately louder than repairing the row: a silent correction leaves a record that looks
consistent and is not, and a difference between what was written and what the engine now produces
is the single most informative event this system can observe.

Values are compared exactly (NaN equals NaN): the engine is deterministic, so a row derived again
from the same checkpoint and the same data is the same row bit for bit. ``available_time`` -- the
moment the row was first written -- is the one column never compared; the row that stays is the
one already written, with its own ``available_time``.

The exception is evidence. Do not delete the ledger to clear it.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pandas as pd

AVAILABLE = "available_time"


class AppendInvarianceError(RuntimeError):
    """A row already on disk came back different. Nothing was written."""


class LedgerError(ValueError):
    """A ledger file, or a batch of rows, that is not the ledger's shape."""


def read_ledger(path: str | Path) -> pd.DataFrame:
    """The ledger at ``path``, or an empty frame when there is none yet."""

    resolved = Path(path)
    if not resolved.is_file():
        return pd.DataFrame()
    return pd.read_parquet(resolved)


def write_atomic(path: str | Path, frame: pd.DataFrame) -> None:
    """Write ``frame`` to ``path`` as Parquet through a temporary file, an fsync and a rename,
    then fsync the directory: a crash leaves the old file or the new one, never a torn one."""

    resolved = Path(path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    temporary = resolved.with_name(f".{resolved.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        frame.to_parquet(temporary, index=False)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, resolved)
    finally:
        temporary.unlink(missing_ok=True)
    descriptor = os.open(resolved.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _missing(value: object) -> bool:
    """Whether a cell is missing (None, NaN, NaT)."""

    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):  # not a scalar
        return False


def _same(before: object, after: object) -> bool:
    """Exact equality of two cells; a missing cell equals only a missing cell."""

    if _missing(before) or _missing(after):
        return _missing(before) and _missing(after)
    if isinstance(before, float | np.floating) and isinstance(after, float | np.floating):
        return float(before) == float(after)
    return bool(before == after)


def merge_rows(existing: pd.DataFrame, rows: pd.DataFrame, *, key: Sequence[str]) -> pd.DataFrame:
    """``existing`` plus the genuinely new rows of ``rows``, sorted by ``key``; refuses
    (``AppendInvarianceError``) when a row of ``rows`` whose key is already there differs from it
    in any column but ``available_time``. Pure: nothing is read or written."""

    key = list(key)
    if rows.empty:
        return existing.reset_index(drop=True)
    if rows.duplicated(key).any():
        raise LedgerError(f"the new rows repeat a key {key}")
    if existing.empty:
        return rows.sort_values(key, kind="mergesort").reset_index(drop=True)
    if list(existing.columns) != list(rows.columns):
        raise LedgerError(
            f"the new rows' columns {list(rows.columns)} are not the ledger's "
            f"{list(existing.columns)}"
        )
    known = pd.MultiIndex.from_frame(existing[key])
    incoming = pd.MultiIndex.from_frame(rows[key])
    overlap = incoming.isin(known)
    if overlap.any():
        prior = existing.set_index(key)
        fresh = rows[overlap].set_index(key)
        compared = [column for column in fresh.columns if column != AVAILABLE]
        for label in fresh.index:
            for column in compared:
                before, after = prior.at[label, column], fresh.at[label, column]
                if not _same(before, after):
                    raise AppendInvarianceError(
                        f"row {label} column {column} was published as {before!r} and now "
                        f"evaluates to {after!r}; nothing written"
                    )
    added = rows[~overlap]
    if added.empty:
        return existing.reset_index(drop=True)
    combined = pd.concat([existing, added], ignore_index=True)
    return combined.sort_values(key, kind="mergesort").reset_index(drop=True)


def ledger_digest(frame: pd.DataFrame) -> str:
    """The sha256 of a ledger's rows: its column names, then each column's values in row order
    (timestamps as UTC microseconds, NaT as the int64 minimum; numbers as little-endian bytes with
    one NaN; text as JSON, missing as null)."""

    digest = hashlib.sha256(f"{len(frame)}|{'|'.join(map(str, frame.columns))}".encode())
    for column in frame.columns:
        series = frame[column]
        digest.update(f"\x1e{column}\x1f".encode())
        if isinstance(series.dtype, pd.DatetimeTZDtype):
            values = series.dt.tz_convert("UTC").dt.as_unit("us")
            digest.update(values.array.asi8.astype("<i8").tobytes())
        elif isinstance(series.dtype, np.dtype) and series.dtype.kind in "fiub":
            values = series.to_numpy().copy()
            if values.dtype.kind == "f":
                values[np.isnan(values)] = np.nan  # one bit pattern for every NaN
            digest.update(values.astype(values.dtype.newbyteorder("<")).tobytes())
        else:
            texts = [None if pd.isna(value) else str(value) for value in series.tolist()]
            digest.update(json.dumps(texts, ensure_ascii=True).encode())
    return digest.hexdigest()


__all__ = [
    "AVAILABLE",
    "AppendInvarianceError",
    "LedgerError",
    "ledger_digest",
    "merge_rows",
    "read_ledger",
    "write_atomic",
]
