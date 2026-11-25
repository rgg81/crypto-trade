"""The forward store's writer: seed it from a frozen generation, then commit hourly appends
(ruling R-FORWARD-STORE; Task 35).

A frozen generation is immutable (files 0444, an id over every byte), and copying ~2 GB of arrays
every hour to extend it is not an option. So the paper desks read a **forward store** instead:

- **Seeded once** from the latest frozen generation, re-hashed in full first. The arrays are
  copied into files preallocated past the data (``capacity``: ``SPARE_HOURS`` more hours and
  ``SPARE_SYMBOLS`` more columns), and the seven tables are copied byte for byte.
- **Extended by appends.** An append writes only rows past the committed ones, and a new symbol's
  column only in those rows. It commits through ``store.APPEND_LOG``: one hash-chained entry with
  the digest of every bar row and OI row it wrote, the symbols it added, its segment of raw rows
  and the sha256 of every table, then the manifest, which is the commit point (``store`` describes
  what a reader verifies).
- **Copy-on-write where it is cheap.** Tables are rewritten whole when they change, under
  content-addressed names (``tables/<name>-<sha16>.parquet``), so a reader holding the previous
  manifest still reads the tables it verified. When the preallocated rows or columns run out, the
  arrays move to a larger layout (``arrays/L<n>``); the previous layout and tables are kept until
  the next commit, then pruned.
- **Segments** (``segments/<seq>/``) are the raw rows each append committed, each with
  ``available_time``, its first fetch time: the point-in-time record of what the desks could see
  and when. Files 0444, directory 0555, never rewritten.

Crash safety: everything an append writes before the manifest is invisible to readers, and the
writer clears it on the next open (uncommitted rows are overwritten, an uncommitted log entry is
dropped, orphan segments, layouts and tables are removed). One writer at a time: ``locked`` takes
an exclusive lock beside the store.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import stat
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow
from numpy.lib.format import open_memmap

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.datasets import SPECS, STRING, TIMESTAMP, DatasetError
from crypto_trade.tournament.v9.policy import POLICY, policy_sha256
from crypto_trade.tournament.v9.snapshot import EXTRA_TABLES, validate_table, verify_generation
from crypto_trade.tournament.v9.store import (
    APPEND_LOG,
    APPENDLOG,
    ARRAYS,
    BAR_ARRAYS,
    BENCHMARKS,
    FORWARD_KIND,
    FORWARD_SCHEMA,
    FORWARD_TABLE_KEYS,
    FORWARD_TABLES,
    MANIFEST,
    OI_ARRAYS,
    TABLES,
    CausalStore,
    GenerationError,
    canonical_json,
    format_time,
    open_forward,
    parse_time,
    region_digest,
    row_digest,
    sha256_file,
    table_digest,
)

LAYOUT_DIR = "arrays"
TABLE_DIR = "tables"
SEGMENT_DIR = "segments"
INCIDENTS = "incidents.jsonl"  # the live append's hash-chained incident log (live_append.py)
# Operational sizes, not tournament rules (ruling R-TRANSPORT-CONSTANTS): how far past the data a
# layout preallocates. A quarter of hours (~2 MB a column) and 64 new listings.
SPARE_HOURS = 13 * 7 * 24
SPARE_SYMBOLS = 64
NOTICES_AVAILABLE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("notice_id", "str"),
    ("symbol", "str"),
    ("available_time", "ts"),
)
_HOUR = pd.Timedelta(hours=1)


class ForwardStoreError(RuntimeError):
    """A forward store that cannot be written: not seeded from this base, or it does not verify."""


class StoreBusyError(RuntimeError):
    """Another writer holds the forward store's lock."""


@contextlib.contextmanager
def locked(root: Path) -> Iterator[None]:
    """Hold the forward store's writer lock (a file beside it), or raise ``StoreBusyError``."""

    root = Path(root)
    root.parent.mkdir(parents=True, exist_ok=True)
    lock = root.parent / f".{root.name}.lock"
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StoreBusyError(f"another writer holds {lock}") from None
        yield
    finally:
        os.close(descriptor)  # closing releases the lock


# --------------------------------------------------------------------------------------------------
# files


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_file(path: Path) -> None:
    with Path(path).open("rb") as stream:
        os.fsync(stream.fileno())


def _fsync_tree(root: Path) -> None:
    """Flush every file and directory under ``root`` (deepest first), and ``root`` itself."""

    paths = sorted(Path(root).rglob("*"), key=lambda path: len(path.parts), reverse=True)
    for path in paths:
        if path.is_file():
            _fsync_file(path)
    for path in [*(p for p in paths if p.is_dir()), Path(root)]:
        _fsync_dir(path)


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    _fsync_dir(path.parent)


def _parquet_bytes(frame: pd.DataFrame, path: Path) -> None:
    frame.to_parquet(path, index=False, compression="zstd")


def _remove_tree(path: Path) -> None:
    for item in [path, *path.rglob("*")]:
        if item.is_dir() and not item.is_symlink():
            item.chmod(stat.S_IRWXU)
    shutil.rmtree(path, ignore_errors=True)


def table_file(name: str, sha: str) -> str:
    """The content-addressed name of a table version, relative to the store."""

    return f"{TABLE_DIR}/{name}-{sha[:16]}.parquet"


def _store_table(root: Path, name: str, source: Path | pd.DataFrame) -> dict[str, Any]:
    """Write a table version (a frame, or a frozen file copied byte for byte) under its
    content-addressed name; return its manifest entry."""

    directory = root / TABLE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f".{name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        if isinstance(source, pd.DataFrame):
            _parquet_bytes(source, temporary)
            rows = len(source)
        else:
            shutil.copyfile(source, temporary)
            rows = len(pd.read_parquet(temporary))
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        sha = sha256_file(temporary)
        relative = table_file(name, sha)
        final = root / relative
        if final.exists():
            if sha256_file(final) != sha:
                raise ForwardStoreError(f"{final} exists with other content")
        else:
            os.replace(temporary, final)
            final.chmod(0o444)
            _fsync_dir(directory)
    finally:
        temporary.unlink(missing_ok=True)
    return {"file": relative, "sha256": sha, "bytes": final.stat().st_size, "rows": rows}


def notices_available_frame(rows: Sequence[Mapping[str, Any]] = ()) -> pd.DataFrame:
    """The forward table ``notices_available`` (``notice_id, symbol, available_time``), checked:
    sorted by ``(notice_id, symbol)``, unique, no nulls, µs UTC."""

    columns = [column for column, _ in NOTICES_AVAILABLE_COLUMNS]
    frame = pd.DataFrame(list(rows), columns=columns)
    frame["notice_id"] = frame["notice_id"].astype("str")
    frame["symbol"] = frame["symbol"].astype("str")
    frame["available_time"] = pd.to_datetime(frame["available_time"], utc=True).astype(TIMESTAMP)
    frame = frame.sort_values(["notice_id", "symbol"], kind="mergesort").reset_index(drop=True)
    return check_notices_available(frame)


def check_notices_available(frame: pd.DataFrame) -> pd.DataFrame:
    columns = [column for column, _ in NOTICES_AVAILABLE_COLUMNS]
    if list(frame.columns) != columns:
        raise DatasetError(f"notices_available: columns {list(frame.columns)} are not {columns}")
    if frame["notice_id"].dtype != STRING or frame["symbol"].dtype != STRING:
        raise DatasetError("notices_available: notice_id and symbol need the str dtype")
    if frame["available_time"].dtype != TIMESTAMP:
        raise DatasetError(f"notices_available: available_time needs {TIMESTAMP}")
    if frame.isna().any().any():
        raise DatasetError("notices_available: a null value")
    if frame.duplicated(["notice_id", "symbol"]).any():
        raise DatasetError("notices_available: a (notice_id, symbol) twice")
    ordered = frame.sort_values(["notice_id", "symbol"], kind="mergesort")
    if not ordered.index.equals(frame.index):
        raise DatasetError("notices_available: rows are not sorted by (notice_id, symbol)")
    return frame


def validate_forward_table(name: str, frame: pd.DataFrame) -> pd.DataFrame:
    """``frame`` if it is canonical for the forward table ``name``."""

    if name == "notices_available":
        return check_notices_available(frame)
    if name not in TABLES:
        raise DatasetError(f"{name} is not a forward table")
    return validate_table(name, frame)


# --------------------------------------------------------------------------------------------------
# segments: the raw rows of one append, each with its first fetch time


def _with_available(spec_columns: Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    return (*spec_columns, ("available_time", "ts"))


SEGMENT_COLUMNS: Mapping[str, tuple[tuple[str, str], ...]] = {
    "bars_1h": _with_available(SPECS["bars_1h"].columns),
    "funding": _with_available(SPECS["funding"].columns),
    "open_interest_1h": SPECS["open_interest_1h"].columns,
    "contract_status": (
        ("symbol", "str"),
        ("status", "str"),
        ("contract_type", "str"),
        ("onboard_time", "ts"),
        ("delivery_time", "ts"),
        ("available_time", "ts"),
    ),
    # The rows each append added to a table (the append-only proof, store._check_table_proofs);
    # funding's are the funding rows above.
    "membership": SPECS["membership"].columns,
    "contracts": SPECS["contracts"].columns,
    "notices": SPECS["notices"].columns,
    "notices_available": NOTICES_AVAILABLE_COLUMNS,
    # The no-notice terminations an append added (ruling R-FORWARD-TERMINATION), each with the
    # time the append that first wrote it ran: the table's rows, and their availability.
    "terminations": _with_available(EXTRA_TABLES["terminations"].columns),
}
TABLE_SEGMENTS = ("membership", "contracts", "notices", "notices_available")
# A termination is known once ``termination_gap_days`` have passed since its last bar ended.
TERMINATION_GAP = pd.Timedelta(days=POLICY.lifecycle.termination_gap_days)


def table_rows(name: str, frame: pd.DataFrame) -> pd.DataFrame:
    """``frame`` (rows of forward table ``name``) in the table's canonical key order."""

    key = list(FORWARD_TABLE_KEYS[name])
    return frame.sort_values(key, kind="mergesort").reset_index(drop=True)


def check_segment(name: str, frame: pd.DataFrame) -> pd.DataFrame:
    """``frame`` if it is canonical for segment dataset ``name``: the dataset's own rules on its
    canonical columns, and an ``available_time`` (µs UTC, never null) no earlier than the row's
    event; a bar is available only after it closed, a termination only once the termination gap
    has passed since its last bar closed."""

    columns = [column for column, _ in SEGMENT_COLUMNS[name]]
    if list(frame.columns) != columns:
        raise DatasetError(f"segment {name}: columns {list(frame.columns)} are not {columns}")
    if name in TABLE_SEGMENTS:
        return validate_forward_table(name, frame)
    available = frame["available_time"]
    if available.dtype != TIMESTAMP or available.isna().any():
        raise DatasetError(f"segment {name}: available_time must be µs UTC and never null")
    if name == "contract_status":
        for column, kind in SEGMENT_COLUMNS[name]:
            want = TIMESTAMP if kind == "ts" else STRING
            if frame[column].dtype != want:
                raise DatasetError(f"segment {name}: {column} needs {want}")
        if frame["symbol"].duplicated().any() or not frame["symbol"].is_monotonic_increasing:
            raise DatasetError(f"segment {name}: symbols must be unique and sorted")
        return frame
    if name == "open_interest_1h":
        return validate_table(name, frame)
    validate_table(name, frame.drop(columns="available_time"))
    if name == "terminations":
        event = frame["last_real_bar"] + _HOUR + TERMINATION_GAP
    else:
        event = frame["open_time"] + _HOUR if name == "bars_1h" else frame["funding_time"]
    if (available < event).any():
        raise DatasetError(f"segment {name}: a row is available before its event")
    return frame


def read_segments(root: Path, name: str) -> pd.DataFrame:
    """Every committed segment row of dataset ``name``, in commit order (the forward record with
    ``available_time``), from a store verified first (``verify="appendlog"``); uncommitted segments
    are ignored."""

    frozen = open_forward(Path(root), verify=APPENDLOG)
    chain = hashchain.read_chain(
        Path(root) / APPEND_LOG, limit=frozen.manifest["appendlog"]["entries"]
    )
    parts = []
    for entry in chain[1:]:
        segment = entry.get("segment")
        if segment and f"{name}.parquet" in segment["files"]:
            parts.append(pd.read_parquet(Path(root) / segment["path"] / f"{name}.parquet"))
    if not parts:
        return empty_frame(SEGMENT_COLUMNS[name])
    return pd.concat(parts, ignore_index=True)


def empty_frame(columns: Sequence[tuple[str, str]]) -> pd.DataFrame:
    """An empty frame with ``columns`` (name, kind) in the canonical dtypes."""

    dtypes = {"ts": TIMESTAMP, "str": STRING, "f8": np.float64, "i8": np.int64, "bool": bool}
    return pd.DataFrame({column: pd.Series([], dtype=dtypes[kind]) for column, kind in columns})


def _write_segment(root: Path, seq: int, frames: Mapping[str, pd.DataFrame], meta: Mapping) -> dict:
    """Write one append's segment (files 0444, directory 0555); return its log record."""

    relative = f"{SEGMENT_DIR}/{seq:06d}"
    final = root / relative
    if final.exists():
        _remove_tree(final)  # uncommitted: a previous run died after writing it
    (root / SEGMENT_DIR).mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{seq:06d}-", dir=root / SEGMENT_DIR))
    try:
        files: dict[str, str] = {}
        for name, frame in sorted(frames.items()):
            path = temporary / f"{name}.parquet"
            _parquet_bytes(check_segment(name, frame), path)
            files[path.name] = sha256_file(path)
        meta_path = temporary / "meta.json"
        meta_path.write_bytes(canonical_json(dict(meta)))
        files[meta_path.name] = sha256_file(meta_path)
        for path in temporary.iterdir():
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
            path.chmod(0o444)
        temporary.chmod(0o555)
        os.rename(temporary, final)
        _fsync_dir(final.parent)
    finally:
        if temporary.exists():
            _remove_tree(temporary)
    return {"path": relative, "files": files}


# --------------------------------------------------------------------------------------------------
# seeding


def _libraries() -> dict[str, str]:
    return {"numpy": np.__version__, "pandas": pd.__version__, "pyarrow": pyarrow.__version__}


def _new_array(path: Path, name: str, capacity: tuple[int, int]) -> np.memmap:
    dtype = np.bool_ if name == "traded" else np.float64
    path.parent.mkdir(parents=True, exist_ok=True)
    array = open_memmap(path, mode="w+", dtype=dtype, shape=capacity)
    array[:] = False if name == "traded" else np.nan
    return array


def _proofs(tables: Mapping[str, pd.DataFrame]) -> dict[str, dict[str, Any]]:
    return {
        name: {"rows": len(frame), "digest": table_digest(name, frame)}
        for name, frame in sorted(tables.items())
    }


def _clear_seedings(root: Path) -> list[str]:
    """Remove what a seed that was killed left beside ``root`` (``.seeding-<name>-*``)."""

    removed = []
    for path in sorted(root.parent.glob(f".seeding-{root.name}-*")):
        _remove_tree(path)
        removed.append(path.name)
    return removed


def oi_rows_at(start: pd.Timestamp, end: pd.Timestamp) -> int:
    """How many OI rows of the grid ``[start, end)`` are available before ``end``: the buckets with
    ``hour + 1h + lag < end`` (the generation's rule)."""

    lag = pd.Timedelta(minutes=POLICY.lifecycle.oi_available_lag_minutes)
    bound = end - _HOUR - lag
    rows = (end - start) // _HOUR
    if bound <= start:
        return 0
    return int(min(rows, -(-(bound - start) // _HOUR)))


def seed(generation_root: Path, root: Path, *, now: pd.Timestamp) -> str:
    """Seed a forward store at ``root`` from the frozen generation at ``generation_root``, which is
    re-hashed in full first; return the forward manifest's id. ``root`` must not hold a store."""

    generation_root, root = Path(generation_root), Path(root)
    if (root / MANIFEST).exists():
        raise ForwardStoreError(f"{root} already holds a forward store")
    if root.exists() and any(root.iterdir()):
        raise ForwardStoreError(f"{root} exists and is not empty: not a place to seed")
    base = verify_generation(generation_root)
    if base["kind"] != "generation":
        raise ForwardStoreError(f"{generation_root} is a {base['kind']}, not a generation")
    store = CausalStore.open(generation_root, verify=False, expected_id=base["id"])
    rows, width = len(store.hours), len(store.symbols)
    start, end = store.start, store.end
    oi_rows = oi_rows_at(start, end)
    capacity = (rows + SPARE_HOURS, width + SPARE_SYMBOLS)
    root.parent.mkdir(parents=True, exist_ok=True)
    _clear_seedings(root)
    temporary = Path(tempfile.mkdtemp(prefix=f".seeding-{root.name}-", dir=root.parent))
    try:
        layout = f"{LAYOUT_DIR}/L0000"
        arrays: dict[str, np.memmap] = {}
        for name in ARRAYS:
            array = _new_array(temporary / layout / f"{name}.npy", name, capacity)
            source = store.raw_array(name)
            filled = oi_rows if name in OI_ARRAYS else rows
            array[:filled, :width] = source[:filled]
            array.flush()
            arrays[name] = array
        tables = {
            name: _store_table(temporary, name, generation_root / f"{name}.parquet")
            for name in TABLES
        }
        tables["notices_available"] = _store_table(
            temporary, "notices_available", notices_available_frame()
        )
        proofs = _proofs(
            {name: pd.read_parquet(temporary / entry["file"]) for name, entry in tables.items()}
        )
        membership = store.raw_table("membership")
        through = None if membership.empty else format_time(membership["week"].max())
        symbols = list(store.symbols)
        payload = {
            "kind": "seed",
            "base": base["id"],
            "base_policy_sha256": base["policy_sha256"],
            "start": format_time(start),
            "rows": rows,
            "width": width,
            "oi_rows": oi_rows,
            "symbols": symbols,
            "bars_sha256": region_digest(arrays, BAR_ARRAYS, rows, width),
            "oi_sha256": region_digest(arrays, OI_ARRAYS, oi_rows, width),
            "tables": {name: entry["sha256"] for name, entry in tables.items()},
            "tables_proof": proofs,
            "layout": layout,
            "end": format_time(end),
            "oi_end": format_time(start + oi_rows * _HOUR),
            "funding_end": format_time(end),
            "membership_through": through,
            "dropped_total": {},
            "policy_sha256": policy_sha256(),
            "at": format_time(now),
        }
        metadata = {}
        if "oi_scope" in base:
            metadata["oi_scope"] = base["oi_scope"]
        for key in (
            "notice_availability_classification",
            "unobserved_trade_data_classification",
            "contract_identity_classification",
            "inactive_funding_domain_classification",
        ):
            marker = base.get("sources", {}).get(key)
            if marker is not None:
                metadata[key] = marker
        payload.update(metadata)
        del arrays
        chain = [hashchain.seal(payload, [])]
        hashchain.write_chain(temporary / APPEND_LOG, chain)
        manifest = _manifest(
            base=base["id"],
            start=start,
            rows=rows,
            oi_rows=oi_rows,
            funding_end=format_time(end),
            membership_through=through,
            capacity=capacity,
            layout=layout,
            symbols=symbols,
            tables=tables,
            chain=chain,
            dropped={},
            metadata=metadata,
        )
        body = canonical_json(manifest)
        _write_atomic(temporary / MANIFEST, body)
        _fsync_tree(temporary)
        if root.exists():
            root.rmdir()  # empty, checked above
        os.rename(temporary, root)
        _fsync_dir(root.parent)
    finally:
        if temporary.exists():
            _remove_tree(temporary)
    return open_forward(root, verify=False).id


def _manifest(
    *,
    base: str,
    start: pd.Timestamp,
    rows: int,
    oi_rows: int,
    funding_end: str,
    membership_through: str | None,
    capacity: tuple[int, int],
    layout: str,
    symbols: Sequence[str],
    tables: Mapping[str, Mapping[str, Any]],
    chain: Sequence[Mapping[str, Any]],
    dropped: Mapping[str, int],
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema": FORWARD_SCHEMA,
        "kind": FORWARD_KIND,
        "base": base,
        "start": format_time(start),
        "end": format_time(start + rows * _HOUR),
        "oi_end": format_time(start + oi_rows * _HOUR),
        "funding_end": funding_end,
        "membership_through": membership_through,
        "shape": [rows, len(symbols)],
        "capacity": list(capacity),
        "layout": layout,
        "symbols": list(symbols),
        "benchmarks": dict(BENCHMARKS),
        "oi_available_lag_minutes": POLICY.lifecycle.oi_available_lag_minutes,
        "policy_sha256": policy_sha256(),
        "tables": {name: dict(entry) for name, entry in sorted(tables.items())},
        "appendlog": {"entries": len(chain), "head": hashchain.head(chain)},
        "libraries": _libraries(),
        "dropped": dict(sorted(dropped.items())),
        **dict(metadata or {}),
    }


# --------------------------------------------------------------------------------------------------
# the writer


class ForwardWriter:
    """The one writer of a forward store, opened under ``locked``.

    Opening verifies the committed store (``verify="appendlog"``) and clears whatever a dead
    writer left uncommitted. An append then ``prepare``s (the rows and new columns it will fill,
    cleared), ``stage_rows`` into the arrays past the committed rows, ``replace_table``s, and
    ``commit``s. Until then readers see nothing of it; abandoning is implicit (the next open
    clears it).
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        try:
            frozen = open_forward(self.root, verify=APPENDLOG)
        except GenerationError as error:
            raise ForwardStoreError(f"{self.root} does not verify: {error}") from error
        self.frozen = frozen
        self.manifest: dict[str, Any] = frozen.manifest
        self.id = frozen.id
        entries = self.manifest["appendlog"]["entries"]
        self.chain = hashchain.read_chain(self.root / APPEND_LOG, limit=entries)
        self.recovered = self._clear_uncommitted()
        self.start: pd.Timestamp = frozen.start
        self.rows, self.width = self.manifest["shape"]
        self.oi_rows = int((parse_time(self.manifest["oi_end"]) - self.start) // _HOUR)
        self.capacity: tuple[int, int] = tuple(self.manifest["capacity"])
        self.layout: str = self.manifest["layout"]
        self.symbols: list[str] = list(self.manifest["symbols"])
        self.added: list[str] = []
        self.staged_rows = self.rows
        self.staged_oi_rows = self.oi_rows
        self.tables: dict[str, dict[str, Any]] = {
            name: dict(entry) for name, entry in self.manifest["tables"].items()
        }
        self.staged_tables: dict[str, pd.DataFrame] = {}  # replaced this append, for the proofs
        self.arrays = self._map(self.layout)

    # -- state -----------------------------------------------------------------------------------

    @property
    def base(self) -> str:
        return self.manifest["base"]

    @property
    def end(self) -> pd.Timestamp:
        return self.start + self.rows * _HOUR

    @property
    def oi_end(self) -> pd.Timestamp:
        return self.start + self.oi_rows * _HOUR

    @property
    def funding_end(self) -> pd.Timestamp:
        return parse_time(self.manifest["funding_end"])

    @property
    def membership_through(self) -> pd.Timestamp | None:
        value = self.manifest["membership_through"]
        return None if value is None else parse_time(value)

    def column(self, symbol: str) -> int | None:
        try:
            return self.symbols.index(symbol)
        except ValueError:
            return None

    def table(self, name: str) -> pd.DataFrame:
        """The committed version of a forward table (a copy)."""

        return pd.read_parquet(self.root / self.manifest["tables"][name]["file"])

    def hour_row(self, stamp: pd.Timestamp) -> int:
        return int((stamp - self.start) // _HOUR)

    def _map(self, layout: str) -> dict[str, np.memmap]:
        arrays = {}
        for name in ARRAYS:
            array = np.load(self.root / layout / f"{name}.npy", mmap_mode="r+", allow_pickle=False)
            if array.shape != self.capacity:
                raise ForwardStoreError(f"{layout}/{name}.npy is not {self.capacity}")
            arrays[name] = array
        return arrays

    def _clear_uncommitted(self) -> list[str]:
        """Drop what a writer that died before its manifest left behind; say what was dropped."""

        dropped: list[str] = []
        try:
            on_disk = hashchain.read_chain(self.root / APPEND_LOG)
        except hashchain.ChainError:
            on_disk = None
        if on_disk is None or len(on_disk) != len(self.chain):
            hashchain.write_chain(self.root / APPEND_LOG, self.chain)
            dropped.append("an uncommitted append-log tail")
        committed = {entry["segment"]["path"] for entry in self.chain[1:] if entry.get("segment")}
        for path in sorted((self.root / SEGMENT_DIR).glob("*")):
            if f"{SEGMENT_DIR}/{path.name}" not in committed:
                _remove_tree(path)
                dropped.append(f"segment {path.name}")
        keep_layouts = {self.manifest["layout"], *(e.get("layout") for e in self.chain[-2:])}
        for path in sorted((self.root / LAYOUT_DIR).glob("*")):
            if f"{LAYOUT_DIR}/{path.name}" not in keep_layouts:
                _remove_tree(path)
                dropped.append(f"layout {path.name} (uncommitted or superseded)")
        keep = {entry["file"] for entry in self.manifest["tables"].values()}
        for entry in self.chain[-2:]:
            keep |= {table_file(name, sha) for name, sha in entry["tables"].items()}
        for path in sorted((self.root / TABLE_DIR).glob("*")):
            if f"{TABLE_DIR}/{path.name}" not in keep:
                path.unlink(missing_ok=True)
                dropped.append(f"table {path.name} (uncommitted or superseded)")
        return dropped

    # -- staging ---------------------------------------------------------------------------------

    def prepare(self, *, rows: int, oi_rows: int, symbols: Sequence[str]) -> None:
        """Make room for an append reaching ``rows`` bar rows, ``oi_rows`` OI rows and the new
        ``symbols`` (new columns, in this order), and clear the uncommitted region it will fill.
        Call once per append, before any ``stage_*``."""

        if rows < self.rows or oi_rows < self.oi_rows or oi_rows > rows:
            raise ForwardStoreError(
                f"an append may only extend: rows {self.rows}->{rows}, OI rows "
                f"{self.oi_rows}->{oi_rows}"
            )
        clash = sorted(set(symbols) & set(self.symbols)) or (
            sorted({s for s in symbols if list(symbols).count(s) > 1})
        )
        if clash:
            raise ForwardStoreError(f"symbols already have a column (or repeat): {clash}")
        width = self.width + len(symbols)
        if rows > self.capacity[0] or width > self.capacity[1]:
            self._relayout(
                (
                    max(self.capacity[0], rows + SPARE_HOURS),
                    max(self.capacity[1], width + SPARE_SYMBOLS),
                )
            )
        for name in BAR_ARRAYS:
            self.arrays[name][self.rows : rows] = False if name == "traded" else np.nan
        for name in OI_ARRAYS:
            self.arrays[name][self.oi_rows : oi_rows] = np.nan
        self.added = list(symbols)
        self.symbols = [*self.symbols[: self.width], *self.added]
        self.staged_rows, self.staged_oi_rows = rows, oi_rows

    def _relayout(self, capacity: tuple[int, int]) -> None:
        """Move the arrays to a larger preallocated layout (copy-on-write of the arrays)."""

        number = int(self.layout.rsplit("L", 1)[1]) + 1
        layout = f"{LAYOUT_DIR}/L{number:04d}"
        if (self.root / layout).exists():
            _remove_tree(self.root / layout)
        arrays: dict[str, np.memmap] = {}
        for name in ARRAYS:
            array = _new_array(self.root / layout / f"{name}.npy", name, capacity)
            filled = self.oi_rows if name in OI_ARRAYS else self.rows
            array[:filled, : self.width] = self.arrays[name][:filled, : self.width]
            array.flush()
            arrays[name] = array
        _fsync_tree(self.root / layout)
        _fsync_dir(self.root / LAYOUT_DIR)
        self.arrays, self.layout, self.capacity = arrays, layout, capacity

    def stage_rows(self, names: Sequence[str], column: int, rows: np.ndarray, values) -> None:
        """Write ``values[name]`` at ``rows`` of ``column`` for each array of ``names``; every row
        must be uncommitted and staged."""

        group = OI_ARRAYS if set(names) <= set(OI_ARRAYS) else BAR_ARRAYS
        first, stop = (
            (self.oi_rows, self.staged_oi_rows)
            if group is OI_ARRAYS
            else (self.rows, self.staged_rows)
        )
        rows = np.asarray(rows, dtype=np.int64)
        if rows.size and (rows.min() < first or rows.max() >= stop):
            raise ForwardStoreError(
                f"rows {rows.min()}..{rows.max()} are outside the staged rows [{first}, {stop}): "
                "a committed row is never rewritten"
            )
        if not 0 <= column < len(self.symbols):
            raise ForwardStoreError(f"column {column} is not a staged column")
        for name in names:
            self.arrays[name][rows, column] = values[name]

    def replace_table(self, name: str, frame: pd.DataFrame) -> None:
        """Stage a new version of a table (written now under its content-addressed name; the
        committed manifest still names the old one until ``commit``)."""

        if name not in FORWARD_TABLES:
            raise ForwardStoreError(f"{name} is not a forward table")
        self.tables[name] = _store_table(self.root, name, validate_forward_table(name, frame))
        self.staged_tables[name] = frame

    # -- commit ----------------------------------------------------------------------------------

    def commit(
        self,
        *,
        funding_end: pd.Timestamp,
        membership_through: pd.Timestamp | None,
        segment: Mapping[str, pd.DataFrame],
        meta: Mapping[str, Any],
        at: pd.Timestamp,
        dropped: Mapping[str, int] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> str:
        """Commit the staged append: digests, segment, log entry, manifest. Returns the new id.

        ``segment`` must hold, for every table replaced, exactly the rows this append added to it
        (``TABLE_SEGMENTS``, and funding's rows): the append-only proof checks it. ``dropped``
        counts the rows this append dropped, by reason (added to the manifest's totals). ``extra``
        adds fields to the log entry (never one the store reads)."""

        metadata = {
            key: self.chain[0][key]
            for key in (
                "oi_scope",
                "notice_availability_classification",
                "unobserved_trade_data_classification",
                "contract_identity_classification",
                "inactive_funding_domain_classification",
            )
            if key in self.chain[0]
        }
        if "oi_scope" in metadata:
            from ..oi_scope import assert_exposure_covered

            assert_exposure_covered(
                metadata["oi_scope"],
                self.symbols,
                self.staged_tables.get("membership", self.frozen.table("membership")),
                self.staged_tables.get("notices", self.frozen.table("notices")),
            )
        for array in self.arrays.values():
            array.flush()  # msync(MS_SYNC): the rows are on disk before the log names them
        width = len(self.symbols)
        bars = [
            row_digest(self.arrays, BAR_ARRAYS, r, width)
            for r in range(self.rows, self.staged_rows)
        ]
        oi = [
            row_digest(self.arrays, OI_ARRAYS, r, width)
            for r in range(self.oi_rows, self.staged_oi_rows)
        ]
        seq = len(self.chain)
        frames = {name: frame for name, frame in segment.items() if len(frame)}
        record = _write_segment(self.root, seq, frames, meta) if frames or meta else None
        through = None if membership_through is None else format_time(membership_through)
        previous = self.chain[-1]["tables_proof"]
        proofs = {**previous, **_proofs(self.staged_tables)}
        totals = dict(self.manifest["dropped"])
        for reason, count in (dropped or {}).items():
            if count:
                totals[reason] = totals.get(reason, 0) + int(count)
        payload = {
            "kind": "append",
            "rows": [self.rows, self.staged_rows],
            "oi_rows": [self.oi_rows, self.staged_oi_rows],
            "width": width,
            "symbols_added": list(self.added),
            "bars": bars,
            "oi": oi,
            "segment": record,
            "tables": {name: entry["sha256"] for name, entry in self.tables.items()},
            "tables_proof": proofs,
            "checkpoint": seq - 1,  # this writer's open verified every segment through here
            "dropped": {k: int(v) for k, v in sorted((dropped or {}).items()) if v},
            "dropped_total": dict(sorted(totals.items())),
            "layout": self.layout,
            "end": format_time(self.start + self.staged_rows * _HOUR),
            "oi_end": format_time(self.start + self.staged_oi_rows * _HOUR),
            "funding_end": format_time(funding_end),
            "membership_through": through,
            "policy_sha256": policy_sha256(),
            "at": format_time(at),
        }
        clash = sorted(set(extra or {}) & set(payload))
        if clash:
            raise ForwardStoreError(f"extra fields may not replace {clash}")
        payload.update(extra or {})
        chain = hashchain.append(self.root / APPEND_LOG, [payload], chain=self.chain)
        manifest = _manifest(
            base=self.base,
            start=self.start,
            rows=self.staged_rows,
            oi_rows=self.staged_oi_rows,
            funding_end=format_time(funding_end),
            membership_through=through,
            capacity=self.capacity,
            layout=self.layout,
            symbols=self.symbols,
            tables=self.tables,
            chain=chain,
            dropped=totals,
            metadata=metadata,
        )
        _write_atomic(self.root / MANIFEST, canonical_json(manifest))
        frozen = open_forward(self.root, verify=False)
        self.frozen, self.manifest, self.id, self.chain = frozen, frozen.manifest, frozen.id, chain
        self.rows, self.oi_rows = self.staged_rows, self.staged_oi_rows
        self.width = width
        self.added = []
        self.staged_tables = {}
        return self.id


__all__ = [
    "INCIDENTS",
    "LAYOUT_DIR",
    "SEGMENT_COLUMNS",
    "SEGMENT_DIR",
    "TABLE_SEGMENTS",
    "SPARE_HOURS",
    "SPARE_SYMBOLS",
    "TABLE_DIR",
    "ForwardStoreError",
    "ForwardWriter",
    "StoreBusyError",
    "check_segment",
    "empty_frame",
    "locked",
    "notices_available_frame",
    "oi_rows_at",
    "read_segments",
    "seed",
    "table_file",
    "table_rows",
    "validate_forward_table",
]
