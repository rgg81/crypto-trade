"""Top-40 V9 canonical dataset schemas and the one frame validator (spec §5).

A canonical frame has exactly its spec's columns, in spec order, with these dtypes:

- ``ts``: ``datetime64[us, UTC]``; naive, ``ns`` and non-UTC columns are refused.
- ``str``: pandas' default ``str`` dtype, ``StringDtype(storage="pyarrow", na_value=nan)``, which is
  what ``read_parquet`` returns. ``object`` and the NA-valued ``string`` dtype are refused: each
  writes different Parquet bytes, and generation ids hash those bytes.
- ``f8`` / ``i8`` / ``bool``: numpy ``float64`` / ``int64`` / ``bool``; nullable extension dtypes
  are refused.

Rows are sorted by the spec's key, and the key is unique; order is positional and ignores the
index. Key, event-time and available-time columns hold no nulls, so every row can be placed in
time, and no row becomes available before its event time. Other columns may hold nulls: a blank OI
bucket stays NaN and a notice may lack a settlement time.
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pandas as pd

from .sdk.identifiers import validate_symbol

TIMESTAMP = pd.DatetimeTZDtype(unit="us", tz="UTC")
STRING = pd.StringDtype(storage="pyarrow", na_value=np.nan)
_NUMPY = {"f8": np.dtype("float64"), "i8": np.dtype("int64"), "bool": np.dtype("bool")}


@dataclasses.dataclass(frozen=True)
class DatasetSpec:
    name: str
    columns: tuple[tuple[str, str], ...]  # (column, dtype), dtype in {"ts","str","f8","i8","bool"}
    key: tuple[str, ...]  # unique key, sort order
    event_time: str  # column
    available_time: str | None  # column or None if == event_time


SPECS: dict[str, DatasetSpec] = {
    spec.name: spec
    for spec in (
        DatasetSpec(
            name="bars_1h",
            columns=(
                ("open_time", "ts"),
                ("symbol", "str"),
                ("open", "f8"),
                ("high", "f8"),
                ("low", "f8"),
                ("close", "f8"),
                ("volume", "f8"),
                ("quote_volume", "f8"),
                ("trades", "i8"),
                ("taker_buy_volume", "f8"),
                ("taker_buy_quote_volume", "f8"),
                ("source", "str"),
            ),
            key=("symbol", "open_time"),
            event_time="open_time",
            available_time=None,  # a bar is available at open_time + 1h (implicit)
        ),
        DatasetSpec(
            name="funding",
            columns=(
                ("funding_time", "ts"),
                ("hour", "ts"),
                ("symbol", "str"),
                ("rate", "f8"),
                ("mark_price", "f8"),
                ("interval_hours", "f8"),
                ("source", "str"),
            ),
            key=("symbol", "funding_time"),
            event_time="funding_time",
            available_time=None,
        ),
        DatasetSpec(
            name="open_interest_1h",
            columns=(
                ("hour", "ts"),
                ("symbol", "str"),
                ("oi", "f8"),
                ("oi_value", "f8"),
                ("n_obs", "i8"),
                ("available_time", "ts"),
            ),
            key=("symbol", "hour"),
            event_time="hour",
            available_time="available_time",
        ),
        DatasetSpec(
            name="klines_1m_events",
            columns=(
                ("notice_id", "str"),
                ("open_time", "ts"),
                ("symbol", "str"),
                ("open", "f8"),
                ("high", "f8"),
                ("low", "f8"),
                ("close", "f8"),
                ("volume", "f8"),
                ("trades", "i8"),
            ),
            # Ruling R-1M-KEY: one CMS notice (notice_id = article code, R-ID) can name several
            # symbols, each with its own 1m window over the same minutes.
            key=("notice_id", "symbol", "open_time"),
            event_time="open_time",
            available_time=None,
        ),
        DatasetSpec(
            name="contracts",
            columns=(
                ("symbol", "str"),
                ("base", "str"),
                ("onboard_time", "ts"),
                ("first_bar", "ts"),
                ("last_real_bar", "ts"),
                ("eligible", "bool"),
                ("reasons", "str"),
                ("archive_only", "bool"),
            ),
            key=("symbol",),
            event_time="onboard_time",  # a contract exists from its onboarding (as V6's mount)
            available_time=None,
        ),
        DatasetSpec(
            name="notices",
            columns=(
                ("notice_id", "str"),
                ("symbol", "str"),
                ("kind", "str"),
                ("announced_at", "ts"),
                ("settlement_at", "ts"),
                ("source", "str"),
                ("title", "str"),
                ("url", "str"),
                ("raw_sha256", "str"),
            ),
            key=("notice_id", "symbol"),
            event_time="announced_at",
            available_time=None,
        ),
        DatasetSpec(
            name="membership",
            columns=(
                ("week", "ts"),
                ("symbol", "str"),
                ("rank", "i8"),
                ("median_quote_volume", "f8"),
            ),
            key=("week", "rank"),
            event_time="week",
            available_time=None,
        ),
    )
}


class DatasetError(ValueError):
    """A frame that is not canonical for its dataset."""


def validate_frame(name: str, frame: pd.DataFrame) -> pd.DataFrame:
    """Return ``frame`` itself if it is canonical for dataset ``name``; else raise DatasetError."""

    spec = SPECS.get(name)
    if spec is None:
        raise DatasetError(f"unknown dataset {name!r}; known: {', '.join(sorted(SPECS))}")
    if not isinstance(frame, pd.DataFrame):
        raise DatasetError(f"{name}: expected a DataFrame, got {type(frame).__name__}")

    expected = [column for column, _ in spec.columns]
    actual = list(frame.columns)
    if actual != expected:
        missing = [column for column in expected if column not in actual]
        extra = [column for column in actual if column not in expected]
        raise DatasetError(
            f"{name}: columns {actual} are not {expected} (missing {missing}, extra {extra})"
        )

    problems = [
        f"{column} is {problem}"
        for column, kind in spec.columns
        if (problem := _dtype_problem(frame[column].dtype, kind))
    ]
    if problems:
        raise DatasetError(f"{name}: non-canonical dtypes: {'; '.join(problems)}")

    required = [*spec.key, spec.event_time]
    if spec.available_time is not None:
        required.append(spec.available_time)
    nulls = {
        column: int(count)
        for column in dict.fromkeys(required)
        if (count := frame[column].isna().sum())
    }
    if nulls:
        raise DatasetError(f"{name}: null values in key or time columns: {nulls}")

    for symbol in frame["symbol"].unique():
        try:
            validate_symbol(symbol)
        except ValueError as error:
            raise DatasetError(f"{name}: invalid symbol: {error}") from error

    if spec.available_time is not None:
        early = (frame[spec.available_time] < frame[spec.event_time]).to_numpy()
        if early.any():
            row = int(np.argmax(early))
            raise DatasetError(
                f"{name}: {int(early.sum())} row(s) have {spec.available_time} before "
                f"{spec.event_time}, first at row {row}: {_key_at(spec, frame, row)}"
            )

    _check_key_order(spec, frame)
    return frame


def _dtype_problem(dtype: object, kind: str) -> str | None:
    if kind == "ts":
        if isinstance(dtype, pd.DatetimeTZDtype) and dtype == TIMESTAMP:
            return None
        naive = "naive " if isinstance(dtype, np.dtype) and dtype.kind == "M" else ""
        return f"{naive}{dtype}, needs {TIMESTAMP}"
    if kind == "str":
        if isinstance(dtype, pd.StringDtype) and dtype == STRING:
            return None
        return f"{dtype!r}, needs pandas' default str dtype {STRING!r} (use .astype('str'))"
    expected = _NUMPY[kind]
    if isinstance(dtype, np.dtype) and dtype == expected:
        return None
    return f"{dtype}, needs numpy {expected}"


def _check_key_order(spec: DatasetSpec, frame: pd.DataFrame) -> None:
    """Raise unless consecutive rows strictly increase in the key, compared lexicographically."""

    if len(frame) < 2:
        return
    tied = np.ones(len(frame) - 1, dtype=bool)  # row i equals row i + 1 on every key column so far
    backwards = np.zeros(len(frame) - 1, dtype=bool)
    for column in spec.key:
        codes, _ = pd.factorize(frame[column], sort=True)  # integer codes in value order
        before, after = codes[:-1], codes[1:]
        backwards |= tied & (before > after)
        tied &= before == after
    if backwards.any():
        row = int(np.argmax(backwards))
        raise DatasetError(
            f"{spec.name}: rows are not sorted by key {spec.key}: row {row + 1} "
            f"{_key_at(spec, frame, row + 1)} sorts before row {row} {_key_at(spec, frame, row)}"
        )
    if tied.any():
        row = int(np.argmax(tied))
        raise DatasetError(
            f"{spec.name}: duplicate key {spec.key} {_key_at(spec, frame, row)} at rows {row} "
            f"and {row + 1} ({int(tied.sum())} duplicate pair(s))"
        )


def _key_at(spec: DatasetSpec, frame: pd.DataFrame, row: int) -> dict[str, object]:
    return {column: frame[column].iat[row] for column in spec.key}
