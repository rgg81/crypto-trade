"""``t8eda``: the researcher's exploratory view of the IS mount (spec §6; plan Task 22).

Shipped in the team kit as the package ``t8eda`` (``kit/lib/t8eda`` re-exports this module), for
notebooks and quick looks in the jail. It is **never** for strategies: a strategy may import only
``t8sdk`` (``source_review.ALLOWED_IMPORT_ROOTS``), so ``import t8eda`` in a ``strategy.py`` is a
``forbidden-import`` finding, and a strategy sees the data only through its ``WeekContext``.

It reads the IS mount the kit is given -- ``$T8_DATA``, or the ``root`` an EDA call names -- whole,
as frozen: every hour up to the mount's cut, which is the holdout start. There is nothing past the
cut to see. Values are the mount's own:

- ``panel(field, freq)``: one bar field as a wide frame, hours (or 8-hour / daily buckets) by
  symbol, in the mount's column order. An hour without a real traded bar (a halt, a placeholder,
  before a listing or after a delisting) is NaN. Coarser frequencies aggregate each field by its
  own rule (``open`` first, ``high`` max, ``low`` min, ``close`` last, volumes and trades summed)
  over the buckets' traded hours; a bucket with none is NaN. Buckets are labelled by their start
  and aligned to UTC midnight.
- ``open_interest(field)``: hourly OI buckets as stored (NaN for a blank bucket). Each is
  available one hour plus ``oi_available_lag_minutes`` after its start, which a strategy's
  ``ctx.open_interest`` respects and this frame does not.
- ``funding()``, ``notices()``: the tables.
- ``universe(week)``: the top-40 of a Monday, by rank.

The mount is found as the kit finds it (``resolve_mount``): a directory named ``is-<id>``, or a
directory holding exactly one such directory. It is opened without re-hashing its files (the jail
binds it read-only); the manifest, the id in its name and the inventory are still checked.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8.sdk.api import BAR_FIELDS, OI_FIELDS
from crypto_trade.tournament.v8.store import MOUNT_PREFIX, CausalStore, GenerationError
from crypto_trade.tournament.v8.windows import Stage, assert_monday, stage_bounds, utc

DATA_ENV = "T8_DATA"
FREQS = {"1h": None, "8h": "8h", "1d": "1D"}
AGGREGATION = {
    "open": "first",
    "high": "max",
    "low": "min",
    "close": "last",
    "volume": "sum",
    "quote_volume": "sum",
    "taker_buy_volume": "sum",
    "taker_buy_quote_volume": "sum",
    "trades": "sum",
}
_MOUNT_NAME = re.compile(rf"{re.escape(MOUNT_PREFIX)}([0-9a-f]{{64}})")
_OPEN: dict[Path, CausalStore] = {}


class MountError(RuntimeError):
    """The IS mount cannot be found or opened, or it is not an IS mount."""


def resolve_mount(data: Path) -> Path:
    """The IS mount at or directly under ``data``: ``data`` itself when it is named ``is-<id>``,
    else the one ``is-<id>`` directory inside it."""

    data = Path(data)
    if _MOUNT_NAME.fullmatch(data.name):
        return data
    try:
        found = sorted(child for child in data.iterdir() if _MOUNT_NAME.fullmatch(child.name))
    except OSError as error:
        raise MountError(f"cannot list {data} for the IS mount (is-<id>): {error}") from error
    if len(found) != 1:
        raise MountError(
            f"{data} is not an IS mount (is-<id>) and holds {len(found)} of them, not exactly one"
        )
    return found[0]


def mount_id(data: Path | None) -> str:
    """The mount's id from its directory name alone -- opening nothing -- or ``"unresolved"``. The
    kit records it in an evaluation's ledger begin, which comes before any data is opened."""

    if data is None:
        return "unresolved"
    try:
        root = resolve_mount(Path(data))
    except MountError:
        return "unresolved"
    match = _MOUNT_NAME.fullmatch(root.name)
    return "unresolved" if match is None else match.group(1)


def open_mount(data: Path) -> CausalStore:
    """The IS mount at ``data`` (see ``resolve_mount``), opened and checked to be one: a mount,
    cut at the holdout start or earlier, holding the whole IS."""

    root = resolve_mount(Path(data))
    try:
        store = CausalStore.open(root, verify=False)
    except (GenerationError, OSError, ValueError) as error:
        raise MountError(f"the IS mount at {root} cannot be opened: {error}") from error
    is_start, is_end = stage_bounds(Stage.IS)
    if store.kind != "mount" or store.cut is None:
        raise MountError(f"{root} is a {store.kind}, not an IS mount")
    if store.cut > is_end:
        raise MountError(f"{root} reaches {store.cut}, past the IS end {is_end}: not an IS mount")
    if store.start > is_start or store.end < is_end:
        raise MountError(f"{root} holds [{store.start}, {store.end}), not the whole IS")
    return store


def mount(root: Path | None = None) -> CausalStore:
    """The IS mount at ``root`` (default ``$T8_DATA``), opened once per process and cached."""

    if root is None:
        named = os.environ.get(DATA_ENV)
        if not named:
            raise MountError(f"no IS mount: ${DATA_ENV} is not set and no root was given")
        root = Path(named)
    key = Path(root).resolve()
    if key not in _OPEN:
        _OPEN[key] = open_mount(key)
    return _OPEN[key]


def clear_cache() -> None:
    """Forget every opened mount (the next call opens it again)."""

    _OPEN.clear()


def panel(field: str, freq: str = "1h", *, root: Path | None = None) -> pd.DataFrame:
    """One bar field (``sdk.api.BAR_FIELDS``) as a wide frame at ``freq`` (``1h``, ``8h``, ``1d``):
    see the module docstring."""

    if field not in BAR_FIELDS:
        raise ValueError(f"unknown bar field {field!r}; fields: {', '.join(BAR_FIELDS)}")
    if freq not in FREQS:
        raise ValueError(f"unknown freq {freq!r}; freqs: {', '.join(FREQS)}")
    store = mount(root)
    traded = np.asarray(store.raw_array("traded"), dtype=np.bool_)
    values = np.array(store.raw_array(f"bars/{field}"), dtype=np.float64)
    values[~traded] = np.nan
    frame = _wide(store, values)
    rule = FREQS[freq]
    if rule is None:
        return frame
    resampled = frame.resample(rule, origin="start_day", label="left", closed="left")
    how = AGGREGATION.get(field, "sum")
    if how == "sum":
        return resampled.sum(min_count=1)
    return resampled.agg(how)


def open_interest(field: str = "oi", *, root: Path | None = None) -> pd.DataFrame:
    """One OI field (``sdk.api.OI_FIELDS``) as a wide hourly frame (NaN for a blank bucket)."""

    if field not in OI_FIELDS:
        raise ValueError(f"unknown open-interest field {field!r}; fields: {', '.join(OI_FIELDS)}")
    store = mount(root)
    return _wide(store, np.array(store.raw_array(f"oi/{field}"), dtype=np.float64))


def funding(*, root: Path | None = None) -> pd.DataFrame:
    """Every funding event of the mount (``funding_time``, ``symbol``, ``rate``, ...)."""

    return mount(root).raw_table("funding")


def notices(*, root: Path | None = None) -> pd.DataFrame:
    """Every lifecycle notice of the mount."""

    return mount(root).raw_table("notices")


def universe(week: str | pd.Timestamp, *, root: Path | None = None) -> pd.DataFrame:
    """The universe of the Monday ``week``: ``symbol``, ``rank``, ``median_quote_volume``."""

    monday = utc(week)
    try:
        assert_monday(monday)
    except (TypeError, ValueError) as error:
        raise ValueError(f"universe() takes a Monday 00:00 UTC: {error}") from error
    table = mount(root).raw_table("membership")
    rows = table.loc[table["week"] == monday, ["symbol", "rank", "median_quote_volume"]]
    return rows.sort_values("rank", kind="stable").reset_index(drop=True)


def _wide(store: CausalStore, values: np.ndarray) -> pd.DataFrame:
    return pd.DataFrame(values, index=store.hours, columns=list(store.symbols))


__all__ = [
    "AGGREGATION",
    "DATA_ENV",
    "FREQS",
    "MountError",
    "clear_cache",
    "funding",
    "mount",
    "mount_id",
    "notices",
    "open_interest",
    "open_mount",
    "panel",
    "resolve_mount",
    "universe",
]
