"""The causal store: the only path from frozen V9 data to a strategy (spec §4-§6; plan Task 12).

A store opens one frozen directory -- a generation (``data/top40v9/gen/<id>/``) or an IS mount
(``data/top40v9/mounts/is-<id>/``) -- and answers the questions a ``WeekContext`` asks at a
decision time ``t0`` with only what was final and available before ``t0``:

- ``bars``: 1h bars opened at ``h < t0``. A bar closes, and becomes available, at ``h + 1h``.
- ``open_interest``: buckets whose ``available_time = h + 1h + lag`` is before ``t0``, so the
  bucket ``[t0 - 1h, t0)`` is never served. ``lag`` is the policy's
  ``oi_available_lag_minutes``, recorded in the manifest and checked when the store opens.
- ``funding``: events with ``funding_time < t0``.
- ``membership``: the universe of week ``t0``; ``membership_history``: weeks ``<= t0``.
- ``notices``: notices with ``announced_at < t0``, from the last ``notices_window_weeks``.

Four more rules close the side doors:

- **A fixed lookback** (R-FIXED-LOOKBACK). How far back a request may reach is capped by the
  policy (``max_lookback_hours`` for bars and OI, ``max_lookback_days`` for funding,
  ``max_lookback_weeks`` for membership history; ``notices_window_weeks`` for notices); a longer
  request is a ``LookbackError``. Within the cap every answer has the shape of its request, never
  of the data: an hourly frame holds exactly ``hours`` rows, the hours ending at the last one
  visible at ``t0``, NaN where there is no data -- before the data start too; funding, membership
  history and notices cover exactly their time window, with whatever events fall inside it. So
  the length of an answer cannot count the hours since the data began.

- **The horizon.** A request at or after the store's horizon -- a mount's cut, a generation's end
  -- is a ``CausalityError``, whatever it asks for.
- **Exposure.** Only symbols exposed at ``t0`` are served: this week's universe, every past
  member, every symbol a notice has named so far, and the BTC/ETH benchmarks. A symbol that lists
  later, or joins the candidate set later, does not exist yet; asking for it is a
  ``CausalityError`` whose message does not say when it will exist.
- **Detached answers.** Every answer is a fresh copy. A frame never holds a view of the
  memory-mapped arrays, whose later rows are the future.

Long answers are ordered by time, then by the order the caller named its symbols (or by rank),
never by symbol name, so renaming the symbols cannot reorder a sum.

``with_transform`` returns a store that answers through a ``StoreTransform`` -- renamed symbols, a
calendar shift, rescaled prices and volumes, corrupted rows after a cut, perturbed prices -- for
the invariance suite. Transforms are applied on read; the files are never touched. The noise of a
corruption or a perturbation is a fixed function of the seed, the field, the hour and the symbol's
name (of the week and the rank, for membership), never of a row or column number: every window
over a cell sees the same value, and a mount and its generation are corrupted identically.

``raw_array`` and ``raw_table`` serve the frozen files themselves, with no causal filtering. They
are for organizer code that builds the engine's market (``simulation.load_market``), never for a
strategy, and a transformed store refuses them.

The manifest is canonical JSON and the store's id is its sha256; ``verify_root`` re-hashes every
file and anchors the id to the directory name (``<id>``, or ``is-<id>`` for a mount) or to an
``expected_id`` the caller already trusts (an activation or freeze record).

A third kind, the **forward store** (``kind="forward"``, ruling R-FORWARD-STORE), is the paper
desks' data: a frozen generation copied once into arrays preallocated past its end, then extended
hourly by the live append (Task 35). It is mutable, so no file hash can bind it; its append log
does instead (see "the forward store" below). ``CausalStore.open(root, verify="appendlog")`` opens
one and checks every row appended since the seed; it answers exactly like a generation over the
rows and columns its manifest has committed.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import math
import numbers
import re
import types
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.sdk.api import BAR_FIELDS, OI_FIELDS, Member
from crypto_trade.tournament.v9.windows import mondays

SCHEMA = "top40-v9-snapshot-v1"
MANIFEST = "manifest.json"
MOUNT_PREFIX = "is-"
KINDS = ("generation", "mount")
BENCHMARKS: Mapping[str, str] = types.MappingProxyType({"BTC": "BTCUSDT", "ETH": "ETHUSDT"})
ARRAYS: tuple[str, ...] = (
    *(f"bars/{field}" for field in BAR_FIELDS),
    "traded",
    *(f"oi/{field}" for field in OI_FIELDS),
)
TABLES: tuple[str, ...] = (
    "funding",
    "membership",
    "notices",
    "contracts",
    "klines_1m_events",
    "exits",
    "terminations",
)
MOUNT_TABLES: tuple[str, ...] = tuple(table for table in TABLES if table != "contracts")
PRICE_FIELDS = frozenset({"open", "high", "low", "close"})
BASE_VOLUME_FIELDS = frozenset({"volume", "taker_buy_volume"})
FUNDING_COLUMNS = ("funding_time", "symbol", "rate", "mark_price", "interval_hours")
MEMBERSHIP_COLUMNS = ("week", "symbol", "rank", "median_quote_volume")
NOTICE_COLUMNS = ("notice_id", "symbol", "kind", "announced_at", "settlement_at")
CORRUPTION_RANGE = (0.2, 5.0)

# The forward (paper) store, ruling R-FORWARD-STORE: a mutable copy of the latest frozen
# generation, its arrays preallocated past the data, plus a hash-chained append log of every row
# appended since (Task 35 writes it: desk/forward_store.py).
FORWARD_SCHEMA = "top40-v9-forward-v1"
FORWARD_KIND = "forward"
APPEND_LOG = "appendlog.jsonl"
APPENDLOG = "appendlog"  # CausalStore.open(..., verify=APPENDLOG)
# The forward store's tables: the generation's, plus when each notice the live desks observed
# became available (``notice_id, symbol, available_time``; the detector's ``observed_at``).
FORWARD_TABLES: tuple[str, ...] = (*TABLES, "notices_available")
# The arrays of one row digest: a bar row (prices, volumes, trades, traded) and an OI row are
# committed separately, because an OI bucket becomes available 1h + lag after its hour, later
# than the bar of the same hour.
BAR_ARRAYS: tuple[str, ...] = (*(f"bars/{field}" for field in BAR_FIELDS), "traded")
OI_ARRAYS: tuple[str, ...] = tuple(f"oi/{field}" for field in OI_FIELDS)
_FORWARD_KEYS = frozenset(
    {
        "schema",
        "kind",
        "base",
        "start",
        "end",
        "oi_end",
        "funding_end",
        "membership_through",
        "shape",
        "capacity",
        "layout",
        "symbols",
        "benchmarks",
        "oi_available_lag_minutes",
        "policy_sha256",
        "tables",
        "appendlog",
        "libraries",
        "dropped",
    }
)
# Each forward table's key: its canonical row order, and how an appended row is identified in the
# append-only proof (R-FORWARD-STORE, Task 35 fix round 1).
FORWARD_TABLE_KEYS: Mapping[str, tuple[str, ...]] = types.MappingProxyType(
    {
        "funding": ("symbol", "funding_time"),
        "membership": ("week", "rank"),
        "notices": ("notice_id", "symbol"),
        "contracts": ("symbol",),
        "klines_1m_events": ("notice_id", "symbol", "open_time"),
        "exits": ("notice_id", "symbol"),
        "terminations": ("symbol", "last_real_bar"),
        "notices_available": ("notice_id", "symbol"),
    }
)
_RELATIVE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")

US_PER_HOUR = 3_600_000_000
US_PER_DAY = 24 * US_PER_HOUR
US_PER_WEEK = 7 * US_PER_DAY
_MANIFEST_KEYS = frozenset(
    {
        "schema",
        "kind",
        "parent",
        "start",
        "end",
        "cut",
        "shape",
        "benchmarks",
        "oi_available_lag_minutes",
        "policy_sha256",
        "files",
        "sources",
        "libraries",
        "dropped",
    }
)
_HEX64 = re.compile(r"[0-9a-f]{64}")
# An adjudicated notice id (ruling R-ID): ``adj-<SYMBOL>-<YYYYMMDDHHMM>``, whatever characters the
# symbol is spelled with (``BTC_USDT``, ``1000SHIBUSDT``, a non-ASCII ticker).
_ADJUDICATED = re.compile(r"adj-(.+)-(\d{12})", re.DOTALL)
# Noise streams: one per corrupted or perturbed quantity, so no two share a draw.
_STREAM = {
    name: index
    for index, name in enumerate(
        (
            *ARRAYS,
            "funding/rate",
            "funding/mark_price",
            "membership/median_quote_volume",
            "membership/order",
            "perturb",
            "perturb/angle",
        ),
        start=1,
    )
}


class CausalityError(RuntimeError):
    """A request at or after the store's horizon, or for a symbol not exposed at ``t0``."""


class LookbackError(ValueError):
    """A request reaching further back than the policy's lookback cap (R-FIXED-LOOKBACK)."""


class GenerationError(RuntimeError):
    """A frozen directory that is not what its manifest says, or a manifest that is not the one
    the directory was frozen with."""


# --------------------------------------------------------------------------------------------------
# shared helpers (the snapshot builder writes what these read)


def canonical_json(value: object) -> bytes:
    """Compact, key-sorted, ASCII, strict JSON: the bytes a manifest id is computed over."""

    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def format_time(value: pd.Timestamp | None) -> str | None:
    """A manifest time: ``YYYY-MM-DDTHH:MM:SS.ffffffZ`` (UTC, microseconds), or ``None``."""

    if value is None:
        return None
    return pd.Timestamp(value).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_time(text: str | None) -> pd.Timestamp | None:
    if text is None:
        return None
    return pd.Timestamp(text).tz_convert("UTC").as_unit("us")


def to_us(values: object) -> np.ndarray:
    """UTC microseconds (int64) of a tz-aware datetime column. NaT becomes the int64 minimum."""

    index = pd.DatetimeIndex(values)
    if index.tz is None:
        raise ValueError("expected tz-aware UTC times")
    return index.tz_convert("UTC").as_unit("us").asi8


def times(us: np.ndarray, name: str | None = None) -> pd.DatetimeIndex:
    """The UTC ``datetime64[us]`` index of int64 microseconds."""

    array = np.asarray(us, dtype=np.int64)
    return pd.DatetimeIndex(array.view("datetime64[us]"), name=name).tz_localize("UTC")


def instant_us(value: pd.Timestamp) -> int:
    return int(pd.Timestamp(value).tz_convert("UTC").value // 1000)


def expected_files(kind: str) -> frozenset[str]:
    """Every file a frozen directory of ``kind`` holds, besides its manifest."""

    tables = TABLES if kind == "generation" else MOUNT_TABLES
    names = {"hours.npy", "symbols.json", *(f"{name}.npy" for name in ARRAYS)}
    return frozenset(names | {f"{table}.parquet" for table in tables})


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError(f"duplicate keys {sorted(keys)}")
    return dict(pairs)


def _no_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def read_manifest(root: Path) -> tuple[dict, str]:
    """The manifest of ``root`` and its id (the sha256 of its bytes), with its shape checked.

    The bytes must be exactly the canonical JSON of their content: the id is computed over
    them, so two spellings of one manifest would be two ids."""

    root = Path(root)
    try:
        body = (root / MANIFEST).read_bytes()
    except FileNotFoundError:
        raise GenerationError(f"no {MANIFEST} under {root}") from None
    try:
        manifest = json.loads(body, object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, UnicodeDecodeError) as error:
        raise GenerationError(f"{root / MANIFEST} is not strict JSON: {error}") from error
    if not isinstance(manifest, dict) or canonical_json(manifest) != body:
        raise GenerationError(
            f"{root / MANIFEST} is not canonical JSON: a frozen manifest is written once, "
            "compact and key-sorted, and its sha256 is the directory's id"
        )
    _check_manifest(manifest)
    return manifest, hashlib.sha256(body).hexdigest()


def _check_manifest(manifest: dict) -> None:
    if set(manifest) - {"oi_scope"} != _MANIFEST_KEYS:
        raise GenerationError(f"manifest keys are {sorted(manifest)}, not {sorted(_MANIFEST_KEYS)}")
    if "oi_scope" in manifest:
        from .oi_scope import metadata_problems

        problems = metadata_problems(
            manifest["oi_scope"], start=manifest["start"], end=manifest["end"]
        )
        if problems:
            raise GenerationError("; ".join(problems))
    if manifest["schema"] != SCHEMA:
        raise GenerationError(f"manifest schema {manifest['schema']!r} is not {SCHEMA!r}")
    kind = manifest["kind"]
    if kind not in KINDS:
        raise GenerationError(f"manifest kind {kind!r} is not one of {KINDS}")
    if (kind == "mount") != (manifest["cut"] is not None) or (
        (kind == "mount") != (manifest["parent"] is not None)
    ):
        raise GenerationError("a mount has a cut and a parent; a generation has neither")
    libraries = manifest["libraries"]
    if not (
        isinstance(libraries, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in libraries.items())
    ):
        raise GenerationError("manifest libraries must map library names to version strings")
    dropped = manifest["dropped"]
    if not (
        isinstance(dropped, dict)
        and all(
            isinstance(counts, dict) and all(isinstance(n, int) for n in counts.values())
            for counts in dropped.values()
        )
    ):
        raise GenerationError("manifest dropped must map datasets to row counts")
    files = manifest["files"]
    if not isinstance(files, dict) or set(files) != expected_files(kind):
        listed = set(files) if isinstance(files, dict) else set()
        odd = sorted(listed ^ expected_files(kind))
        raise GenerationError(f"the manifest's file list is wrong: {odd} unexpected or missing")
    for name, entry in files.items():
        if not (
            isinstance(entry, dict)
            and isinstance(entry.get("sha256"), str)
            and _HEX64.fullmatch(entry["sha256"])
            and isinstance(entry.get("bytes"), int)
        ):
            raise GenerationError(f"manifest entry for {name} lacks a sha256 or a byte count")


def _anchor(root: Path, kind: str, manifest_id: str, expected_id: str | None) -> None:
    """The id must be one the caller trusts: ``expected_id``, or else the directory's name."""

    if expected_id is not None:
        if expected_id != manifest_id:
            raise GenerationError(
                f"manifest id {manifest_id} is not the expected id {expected_id}: the directory "
                "was modified, or it is another one"
            )
        return
    name = Path(root).resolve().name
    prefix = MOUNT_PREFIX if kind == "mount" else ""
    named = name[len(prefix) :] if name.startswith(prefix) else ""
    if not _HEX64.fullmatch(named):
        raise GenerationError(
            f"{root} is not named after its id ({prefix}<sha256>), so nothing anchors its "
            "manifest; keep the frozen name or pass expected_id"
        )
    if named != manifest_id:
        raise GenerationError(
            f"manifest id {manifest_id} does not match the directory name {name}: the manifest "
            "was modified after the directory was frozen"
        )


def check_inventory(root: Path, manifest: dict) -> None:
    """The files present are exactly the manifest's, regular, at the recorded sizes."""

    root = Path(root)
    present = set()
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise GenerationError(f"{relative} is a symbolic link; a frozen directory holds none")
        if path.is_dir():
            continue
        if not path.is_file():
            raise GenerationError(f"{relative} is not a regular file")
        present.add(relative)
    expected = set(manifest["files"]) | {MANIFEST}
    missing, extra = sorted(expected - present), sorted(present - expected)
    if missing or extra:
        raise GenerationError(f"{root}: missing files {missing}, unmanifested files {extra}")
    for name, entry in manifest["files"].items():
        size = (root / name).stat().st_size
        if size != entry["bytes"]:
            raise GenerationError(f"{name}: {size} bytes, the manifest says {entry['bytes']}")


def verify_root(root: Path, *, expected_id: str | None = None) -> dict:
    """Re-hash every file of a frozen directory against its manifest and anchor the manifest's
    id; return the manifest with its ``"id"`` added. Raises ``GenerationError``."""

    root = Path(root)
    manifest, manifest_id = read_manifest(root)
    _anchor(root, manifest["kind"], manifest_id, expected_id)
    check_inventory(root, manifest)
    for name, entry in sorted(manifest["files"].items()):
        if sha256_file(root / name) != entry["sha256"]:
            raise GenerationError(f"{name}: its sha256 is not the manifest's: the file changed")
    return {**manifest, "id": manifest_id}


# --------------------------------------------------------------------------------------------------
# deterministic noise: a fixed function of (seed, stream, row, column)


def _mix(x: np.ndarray) -> np.ndarray:
    """The splitmix64 finaliser on uint64 (arithmetic wraps modulo 2**64)."""

    x = x + np.uint64(0x9E3779B97F4A7C15)
    x = (x ^ (x >> np.uint64(30))) * np.uint64(0xBF58476D1CE4E5B9)
    x = (x ^ (x >> np.uint64(27))) * np.uint64(0x94D049BB133111EB)
    return x ^ (x >> np.uint64(31))


def _noise_label(name: str) -> int:
    """A symbol's 64-bit noise label: a hash of its name, so noise follows the symbol, not the
    column it happens to occupy in one store's files."""

    return int.from_bytes(hashlib.blake2b(name.encode(), digest_size=8).digest(), "little")


def _unit(seed: int, stream: str, stamps: np.ndarray, labels: np.ndarray) -> np.ndarray:
    """A uniform ``[0, 1)`` number per (time, label), broadcasting like ``stamps + labels``:
    pass a column of times and a row of labels for a block, or two equal vectors for rows."""

    key = _mix(np.array([(seed * 1_000_003 + _STREAM[stream]) % 2**64], dtype=np.uint64))[0]
    mixed = _mix(np.asarray(stamps, dtype=np.int64).astype(np.uint64) ^ key)
    bits = _mix(mixed ^ np.asarray(labels, dtype=np.uint64)) >> np.uint64(11)
    return bits.astype(np.float64) * 2.0**-53


def _normal(seed: int, stamps: np.ndarray, labels: np.ndarray) -> np.ndarray:
    """A standard normal number per (time, label) (Box-Muller over two independent streams)."""

    radius = np.sqrt(-2.0 * np.log1p(-_unit(seed, "perturb", stamps, labels)))
    return radius * np.cos(2.0 * np.pi * _unit(seed, "perturb/angle", stamps, labels))


def _corruption(seed: int, stream: str, stamps: np.ndarray, labels: np.ndarray) -> np.ndarray:
    low, high = CORRUPTION_RANGE
    return low + (high - low) * _unit(seed, stream, stamps, labels)


# --------------------------------------------------------------------------------------------------
# transforms


@dataclasses.dataclass(frozen=True)
class StoreTransform:
    """How a transformed store differs from its files (the invariance suite, Task 19).

    - ``rename``: symbol names to new, unique names. It must map every name the store can return
      (``store.names``); other keys are ignored, so one mapping serves a generation and its
      mounts. Notice ids of the adjudicated form ``adj-<SYMBOL>-<YYYYMMDDHHMM>`` follow the rename
      and the shift, whatever the symbol's characters; CMS codes carry neither a name nor a date
      and are left alone.
    - ``shift``: added to every timestamp, the grid, the weeks and the horizon (whole hours).
    - ``price_scale``: multiplies bar prices and funding mark prices.
    - ``volume_scale``: multiplies base volumes (``volume``, ``taker_buy_volume``) and OI
      contracts (``oi``); quote volumes, ``oi_value`` and trade counts are unchanged.
    - ``corrupt_after`` + ``corrupt_seed``: every row not yet visible at ``t0 = corrupt_after``
      (bars at or after it, OI buckets available at or after it, funding at or after it, weeks
      after it) multiplied by a factor in ``[0.2, 5)``, and the universe of those weeks shuffled
      across ranks. ``corrupt_after`` is in the transformed (shifted) time.
    - ``perturb_sigma`` + ``perturb_seed``: bar prices multiplied by ``1 + N(0, sigma)``, one
      factor per bar, so each bar keeps its shape.
    """

    rename: Mapping[str, str] | None = None
    shift: pd.Timedelta | None = None
    price_scale: float = 1.0
    volume_scale: float = 1.0
    corrupt_after: pd.Timestamp | None = None
    corrupt_seed: int | None = None
    perturb_sigma: float = 0.0
    perturb_seed: int | None = None

    def __post_init__(self) -> None:
        if self.rename is not None:
            mapping = dict(self.rename)
            for old, new in mapping.items():
                if not (isinstance(old, str) and old and isinstance(new, str) and new):
                    raise ValueError(f"rename maps symbol names to names, got {old!r}: {new!r}")
            if len(set(mapping.values())) != len(mapping):
                raise ValueError("rename targets must be unique: two symbols would share a name")
            object.__setattr__(self, "rename", types.MappingProxyType(mapping))
        if self.shift is not None:
            shift = pd.Timedelta(self.shift)
            if shift.value % (US_PER_HOUR * 1000):
                raise ValueError(f"shift {shift} is not a multiple of a whole hour")
            object.__setattr__(self, "shift", shift)
        for name in ("price_scale", "volume_scale"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, numbers.Real):
                raise ValueError(f"{name} must be a number, got {value!r}")
            if not (math.isfinite(value) and value > 0):
                raise ValueError(f"{name} must be finite and positive, got {value!r}")
            object.__setattr__(self, name, float(value))
        if (self.corrupt_after is None) != (self.corrupt_seed is None):
            raise ValueError(
                "corrupt_after and corrupt_seed go together: a corruption needs a seed"
            )
        if self.corrupt_after is not None:
            when = self.corrupt_after
            if not isinstance(when, pd.Timestamp) or when.tzinfo is None:
                raise ValueError(f"corrupt_after must be a tz-aware Timestamp, got {when!r}")
            _check_seed(self.corrupt_seed, "corrupt_seed")
        sigma = self.perturb_sigma
        if isinstance(sigma, bool) or not isinstance(sigma, numbers.Real):
            raise ValueError(f"perturb_sigma must be a number, got {sigma!r}")
        if not (math.isfinite(sigma) and sigma >= 0):
            raise ValueError(f"perturb_sigma must be finite and non-negative, got {sigma!r}")
        object.__setattr__(self, "perturb_sigma", float(sigma))
        if sigma > 0 and self.perturb_seed is None:
            raise ValueError("a perturbation needs perturb_seed")
        if self.perturb_seed is not None:
            _check_seed(self.perturb_seed, "perturb_seed")


def _check_seed(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, numbers.Integral) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")


# --------------------------------------------------------------------------------------------------
# the frozen directory


class _Frozen:
    """One opened frozen directory: its grid, and arrays and tables loaded on first use."""

    def __init__(self, root: Path, manifest: dict, store_id: str) -> None:
        self.root = Path(root)
        self.manifest = manifest
        self.id = store_id
        self.kind = manifest["kind"]
        self.start = parse_time(manifest["start"])
        self.end = parse_time(manifest["end"])  # the horizon: a generation's end, a mount's cut
        self.cut = parse_time(manifest["cut"])
        self.horizon_us = instant_us(self.end)
        lag = manifest["oi_available_lag_minutes"]
        if lag != POLICY.lifecycle.oi_available_lag_minutes:
            raise GenerationError(
                f"{root} was frozen with an OI lag of {lag} min; the policy's lag is "
                f"{POLICY.lifecycle.oi_available_lag_minutes} min: rebuild it"
            )
        self.lag_us = int(lag) * 60_000_000
        rows, width = manifest["shape"]
        hours = np.load(self.root / "hours.npy", allow_pickle=False)
        start_us = instant_us(self.start)
        grid = start_us + np.arange(rows, dtype=np.int64) * US_PER_HOUR
        if hours.dtype != np.int64 or not np.array_equal(hours, grid):
            raise GenerationError(f"{root}: hours.npy is not the hourly grid of its manifest")
        if start_us + rows * US_PER_HOUR != self.horizon_us:
            raise GenerationError(f"{root}: the grid does not end at the manifest's end")
        hours.flags.writeable = False
        self.hours_us = hours
        symbols = json.loads((self.root / "symbols.json").read_text())
        if (
            not isinstance(symbols, list)
            or len(symbols) != width
            or not all(isinstance(s, str) and s for s in symbols)
            or symbols != sorted(set(symbols))
        ):
            raise GenerationError(f"{root}: symbols.json is not {width} sorted, unique names")
        self.symbols = tuple(symbols)
        self.column = {symbol: index for index, symbol in enumerate(symbols)}
        benchmarks = manifest["benchmarks"]
        if benchmarks != dict(BENCHMARKS) or not set(benchmarks.values()) <= set(symbols):
            raise GenerationError(f"{root}: the benchmarks are not BTCUSDT and ETHUSDT")
        self.benchmarks = dict(benchmarks)
        self.weeks_us = mondays(self.start, self.end).asi8
        self._caches()

    def _caches(self) -> None:
        self._arrays: dict[str, np.ndarray] = {}
        self._tables: dict[str, pd.DataFrame] = {}
        self._funding: tuple | None = None
        self._membership: tuple | None = None
        self._notices: tuple | None = None
        self._exposure: tuple | None = None
        self._exposed: dict[int, frozenset[str]] = {}

    def tables(self) -> tuple[str, ...]:
        return TABLES if self.kind == "generation" else MOUNT_TABLES

    def array(self, name: str) -> np.ndarray:
        if name not in self._arrays:
            array = np.load(self.root / f"{name}.npy", mmap_mode="r", allow_pickle=False)
            dtype = np.bool_ if name == "traded" else np.float64
            shape = (len(self.hours_us), len(self.symbols))
            if array.dtype != dtype or array.shape != shape:
                raise GenerationError(f"{name}.npy is {array.dtype} {array.shape}, not {shape}")
            self._arrays[name] = array
        return self._arrays[name]

    def table(self, name: str) -> pd.DataFrame:
        if name not in self._tables:
            self._tables[name] = pd.read_parquet(self.root / f"{name}.parquet")
        return self._tables[name]

    def block(self, name: str, begin: int, stop: int, names: list[str]) -> np.ndarray:
        """A fresh ``(stop - begin, len(names))`` copy of an array; NaN for names it lacks."""

        out = np.full((max(0, stop - begin), len(names)), np.nan)
        columns = [self.column.get(name_, -1) for name_ in names]
        present = [i for i, column in enumerate(columns) if column >= 0]
        if present and stop > begin:
            out[:, present] = self.array(name)[begin:stop, [columns[i] for i in present]]
        return out

    def labels(self, names: list[str]) -> np.ndarray:
        return np.array([_noise_label(name) for name in names], dtype=np.uint64)

    # -- tables, indexed once ----------------------------------------------------------------------

    def funding(self) -> tuple[np.ndarray, np.ndarray, dict[str, tuple[int, int]], pd.DataFrame]:
        """Funding times (µs), symbols, each symbol's row span, and the frame (rows sorted by
        symbol, then time)."""

        if self._funding is None:
            frame = self.table("funding")
            stamps = to_us(frame["funding_time"])
            symbols = frame["symbol"].to_numpy(dtype=object)
            spans: dict[str, tuple[int, int]] = {}
            if len(symbols):
                cuts = np.flatnonzero(symbols[1:] != symbols[:-1]) + 1
                for a, b in zip([0, *cuts], [*cuts, len(symbols)], strict=True):
                    spans[str(symbols[a])] = (int(a), int(b))
            self._funding = (stamps, symbols, spans, frame)
        return self._funding

    def funding_rows(self, low: int, high: int, names: list[str]) -> np.ndarray:
        """Rows with ``low <= funding_time < high`` for ``names``, by time then name position."""

        stamps, _, spans, _ = self.funding()
        parts, positions = [], []
        for position, name in enumerate(names):
            span = spans.get(name)
            if span is None:
                continue
            a, b = span
            first = a + int(np.searchsorted(stamps[a:b], low, side="left"))
            last = a + int(np.searchsorted(stamps[a:b], high, side="left"))
            parts.append(np.arange(first, last, dtype=np.int64))
            positions.append(np.full(last - first, position, dtype=np.int64))
        if not parts:
            return np.zeros(0, dtype=np.int64)
        rows, position = np.concatenate(parts), np.concatenate(positions)
        return rows[np.lexsort((position, stamps[rows]))]

    def membership(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Weeks (µs), symbols, ranks and volumes, in (week, rank) order."""

        if self._membership is None:
            frame = self.table("membership")
            self._membership = (
                to_us(frame["week"]),
                frame["symbol"].to_numpy(dtype=object),
                frame["rank"].to_numpy(dtype=np.int64),
                frame["median_quote_volume"].to_numpy(dtype=np.float64),
            )
        return self._membership

    def notices(self) -> tuple[np.ndarray, pd.DataFrame]:
        """Announcement times (µs) and the served columns, in (announced_at, notice_id, symbol)
        order."""

        if self._notices is None:
            frame = self.table("notices")[list(NOTICE_COLUMNS)]
            frame = frame.sort_values(["announced_at", "notice_id", "symbol"], kind="mergesort")
            frame = frame.reset_index(drop=True)
            self._notices = (to_us(frame["announced_at"]), frame)
        return self._notices

    def notice_visible_from(self) -> np.ndarray:
        """Per row of ``notices()``, the first decision instant (µs) that may see it. A frozen
        notice is visible once announced: from ``announced_at`` + 1 µs."""

        return self.notices()[0] + 1

    def exposure(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, frozenset[str]]:
        """Each symbol's first membership week and first announcement, sorted by time, and every
        name the store can return."""

        if self._exposure is None:
            weeks, symbols, _, _ = self.membership()
            first_week: dict[str, int] = {}
            for week, symbol in zip(weeks.tolist(), symbols.tolist(), strict=True):
                first_week.setdefault(symbol, week)  # weeks ascend
            _, notices = self.notices()
            first_notice: dict[str, int] = {}
            visible = self.notice_visible_from().tolist()
            for when, symbol in zip(visible, notices["symbol"].tolist(), strict=True):
                first_notice[symbol] = min(when, first_notice.get(symbol, when))
            member_names = sorted(first_week, key=lambda s: (first_week[s], s))
            notice_names = sorted(first_notice, key=lambda s: (first_notice[s], s))
            names = frozenset(self.symbols) | set(first_week) | set(first_notice)
            self._exposure = (
                np.array([first_week[s] for s in member_names], dtype=np.int64),
                np.array(member_names, dtype=object),
                np.array([first_notice[s] for s in notice_names], dtype=np.int64),
                np.array(notice_names, dtype=object),
                names,
            )
        return self._exposure

    def exposed(self, t_us: int) -> frozenset[str]:
        if t_us not in self._exposed:
            weeks, members, announced, noticed, _ = self.exposure()
            joined = int(np.searchsorted(weeks, t_us, side="right"))  # weeks <= t0
            named = int(np.searchsorted(announced, t_us, side="right"))  # visible by t0
            self._exposed[t_us] = frozenset(
                [*members[:joined].tolist(), *noticed[:named].tolist(), *self.benchmarks.values()]
            )
        return self._exposed[t_us]


# --------------------------------------------------------------------------------------------------
# the forward store (ruling R-FORWARD-STORE; written by Task 35's desk/forward_store.py)
#
# A forward store is the paper desks' data: the latest frozen generation, copied once into arrays
# preallocated past its end (``capacity``), and extended every hour with the bars, funding, OI and
# notices observed live. Copying a 2 GB generation every hour is not an option, so the store is
# mutable, and integrity comes from its append log instead of from file hashes:
#
# - the **seed** entry binds the base generation's id and the digests of the copied region;
# - each **append** entry binds the digest of every bar row and every OI row it wrote, the
#   symbols it added (new columns), its segment of raw rows and the sha256 of every table;
# - the **manifest** commits: it names the log's length and head, the committed rows and columns,
#   and the table files. A reader sees only what the manifest committed; the rows and columns past
#   it are a writer's work in progress.
#
# Rows are final once committed: a later append writes only rows past the committed ones, and a
# new symbol's column only in those rows (every earlier cell of it stays NaN). Tables are written
# under content-addressed names, so a reader holding an older manifest still reads the tables it
# verified.


def row_digest(arrays: Mapping[str, np.ndarray], names: Sequence[str], row: int, width: int) -> str:
    """The sha256 of row ``row`` of ``arrays`` (``names`` in order), its first ``width`` columns."""

    digest = hashlib.sha256(f"row {row} width {width}".encode())
    for name in names:
        digest.update(np.ascontiguousarray(arrays[name][row, :width]).tobytes())
    return digest.hexdigest()


def region_digest(
    arrays: Mapping[str, np.ndarray], names: Sequence[str], rows: int, width: int
) -> str:
    """The sha256 of the block ``[:rows, :width]`` of ``arrays`` (``names`` in order)."""

    digest = hashlib.sha256(f"rows {rows} width {width}".encode())
    step = 4096
    for name in names:
        array = arrays[name]
        for begin in range(0, rows, step):
            block = array[begin : min(rows, begin + step), :width]
            digest.update(np.ascontiguousarray(block).tobytes())
    return digest.hexdigest()


def read_forward_manifest(root: Path) -> tuple[dict, str]:
    """A forward store's manifest, checked, and its id (the sha256 of its bytes)."""

    root = Path(root)
    try:
        body = (root / MANIFEST).read_bytes()
    except FileNotFoundError:
        raise GenerationError(f"no {MANIFEST} under {root}") from None
    try:
        manifest = json.loads(body, object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, UnicodeDecodeError) as error:
        raise GenerationError(f"{root / MANIFEST} is not strict JSON: {error}") from error
    if not isinstance(manifest, dict) or canonical_json(manifest) != body:
        raise GenerationError(f"{root / MANIFEST} is not canonical JSON")
    _check_forward_manifest(manifest)
    return manifest, hashlib.sha256(body).hexdigest()


def _pair(value: object, what: str) -> tuple[int, int]:
    if not (
        isinstance(value, list)
        and len(value) == 2
        and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in value)
    ):
        raise GenerationError(f"forward manifest {what} must be two whole numbers, not {value!r}")
    return value[0], value[1]


def _relative(value: object, what: str) -> str:
    if (
        not isinstance(value, str)
        or not _RELATIVE.fullmatch(value)
        or any(part in (".", "..") for part in value.split("/"))
    ):
        raise GenerationError(f"forward manifest {what} is not a relative path: {value!r}")
    return value


def _check_forward_manifest(manifest: dict) -> None:
    metadata_keys = {
        "oi_scope",
        "notice_availability_classification",
        "unobserved_trade_data_classification",
        "contract_identity_classification",
        "inactive_funding_domain_classification",
    }
    if set(manifest) - metadata_keys != _FORWARD_KEYS:
        odd = sorted((set(manifest) - metadata_keys) ^ _FORWARD_KEYS)
        raise GenerationError(f"forward manifest keys are wrong: {odd} unexpected or missing")
    if "oi_scope" in manifest:
        from .oi_scope import metadata_problems

        problems = metadata_problems(manifest["oi_scope"], start=manifest["start"])
        if problems:
            raise GenerationError("; ".join(problems))
    if manifest["schema"] != FORWARD_SCHEMA or manifest["kind"] != FORWARD_KIND:
        raise GenerationError(
            f"not a forward store: schema {manifest['schema']!r}, kind {manifest['kind']!r}"
        )
    if not (isinstance(manifest["base"], str) and _HEX64.fullmatch(manifest["base"])):
        raise GenerationError("forward manifest base is not a generation id")
    rows, width = _pair(manifest["shape"], "shape")
    capacity_rows, capacity_width = _pair(manifest["capacity"], "capacity")
    if not (0 < width <= capacity_width and rows <= capacity_rows):
        raise GenerationError(f"forward shape {[rows, width]} does not fit capacity")
    start = parse_time(manifest["start"])
    end = parse_time(manifest["end"])
    oi_end = parse_time(manifest["oi_end"])
    funding_end = parse_time(manifest["funding_end"])
    if instant_us(start) % US_PER_HOUR or end != start + pd.Timedelta(hours=rows):
        raise GenerationError("forward manifest end is not start + shape rows hours")
    if not (start <= oi_end <= end) or (oi_end - start) % pd.Timedelta(hours=1):
        raise GenerationError("forward manifest oi_end is not a committed hour")
    if not start <= funding_end <= end:
        raise GenerationError("forward manifest funding_end is outside the grid")
    if manifest["membership_through"] is not None:
        parse_time(manifest["membership_through"])
    symbols = manifest["symbols"]
    if (
        not isinstance(symbols, list)
        or len(symbols) != width
        or not all(isinstance(s, str) and s for s in symbols)
        or len(set(symbols)) != width
    ):
        raise GenerationError(f"forward manifest symbols are not {width} unique names")
    benchmarks = manifest["benchmarks"]
    if benchmarks != dict(BENCHMARKS) or not set(benchmarks.values()) <= set(symbols):
        raise GenerationError("forward manifest benchmarks are not BTCUSDT and ETHUSDT")
    _relative(manifest["layout"], "layout")
    tables = manifest["tables"]
    if not isinstance(tables, dict) or set(tables) != set(FORWARD_TABLES):
        raise GenerationError(f"forward manifest tables must be exactly {FORWARD_TABLES}")
    for name, entry in tables.items():
        if not (
            isinstance(entry, dict)
            and set(entry) == {"file", "sha256", "bytes", "rows"}
            and isinstance(entry["sha256"], str)
            and _HEX64.fullmatch(entry["sha256"])
            and isinstance(entry["bytes"], int)
            and isinstance(entry["rows"], int)
        ):
            raise GenerationError(f"forward manifest table {name} is not file/sha256/bytes/rows")
        _relative(entry["file"], f"table {name}")
    log = manifest["appendlog"]
    if not (
        isinstance(log, dict)
        and set(log) == {"entries", "head"}
        and isinstance(log["entries"], int)
        and log["entries"] >= 1
        and isinstance(log["head"], str)
        and _HEX64.fullmatch(log["head"])
    ):
        raise GenerationError("forward manifest appendlog must name entries >= 1 and a head")
    libraries = manifest["libraries"]
    if not (
        isinstance(libraries, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in libraries.items())
    ):
        raise GenerationError("forward manifest libraries must map names to version strings")
    dropped = manifest["dropped"]
    if not (
        isinstance(dropped, dict)
        and all(
            isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)
            for k, v in dropped.items()
        )
    ):
        raise GenerationError("forward manifest dropped must map reasons to row counts")


def table_digest(name: str, frame: pd.DataFrame) -> str:
    """The digest of a forward table's rows in its canonical key order (``FORWARD_TABLE_KEYS``):
    the append-only proof compares versions by it. Timestamps hash as µs (NaT as the int64
    minimum), numbers as little-endian bytes (one NaN), text as its sorted distinct values plus
    each row's code."""

    key = list(FORWARD_TABLE_KEYS[name])
    ordered = frame.sort_values(key, kind="mergesort").reset_index(drop=True)
    digest = hashlib.sha256(f"{name}|{len(ordered)}|{'|'.join(map(str, ordered.columns))}".encode())
    for column in ordered.columns:
        series = ordered[column]
        digest.update(f"\x1e{column}\x1f".encode())
        if isinstance(series.dtype, pd.DatetimeTZDtype):
            digest.update(to_us(series).astype("<i8").tobytes())
        elif isinstance(series.dtype, np.dtype) and series.dtype.kind in "fiub":
            values = series.to_numpy().copy()
            if values.dtype.kind == "f":
                values[np.isnan(values)] = np.nan  # one bit pattern for every NaN
            digest.update(
                np.ascontiguousarray(values).astype(values.dtype.newbyteorder("<")).tobytes()
            )
        else:
            codes, uniques = pd.factorize(series, sort=True, use_na_sentinel=True)
            texts = [str(value) for value in uniques]
            digest.update(json.dumps(texts, ensure_ascii=True).encode())
            digest.update(codes.astype("<i8").tobytes())
    return digest.hexdigest()


class _Forward(_Frozen):
    """One opened forward store: the committed grid and symbols, arrays as views of the
    preallocated files cut to the committed rows and columns, tables by their committed file."""

    def __init__(self, root: Path, manifest: dict, store_id: str) -> None:
        self.root = Path(root)
        self.manifest = manifest
        self.id = store_id
        self.kind = FORWARD_KIND
        self.start = parse_time(manifest["start"])
        self.end = parse_time(manifest["end"])
        self.cut = None
        self.horizon_us = instant_us(self.end)
        lag = manifest["oi_available_lag_minutes"]
        if lag != POLICY.lifecycle.oi_available_lag_minutes:
            raise GenerationError(
                f"{root} was written with an OI lag of {lag} min; the policy's lag is "
                f"{POLICY.lifecycle.oi_available_lag_minutes} min"
            )
        self.lag_us = int(lag) * 60_000_000
        rows, _ = manifest["shape"]
        self.capacity = tuple(manifest["capacity"])
        hours = instant_us(self.start) + np.arange(rows, dtype=np.int64) * US_PER_HOUR
        hours.flags.writeable = False
        self.hours_us = hours
        self.symbols = tuple(manifest["symbols"])
        self.column = {symbol: index for index, symbol in enumerate(self.symbols)}
        self.benchmarks = dict(manifest["benchmarks"])
        self.weeks_us = mondays(self.start, self.end).asi8
        self.layout = self.root / manifest["layout"]
        self._caches()
        self._visible: np.ndarray | None = None

    def tables(self) -> tuple[str, ...]:
        return FORWARD_TABLES

    def notice_visible_from(self) -> np.ndarray:
        """A forward notice is visible to a decision at ``t0`` once announced before it and
        available by the decision's run, ``t0 + paper_watermark_hours`` (its
        ``notices_available.available_time``; a frozen notice is available when announced). So a
        notice observed late never changes a past week's answers: decision parity holds."""

        if self._visible is None:
            announced, frame = self.notices()
            table = self.table("notices_available")
            lookup = dict(
                zip(
                    zip(table["notice_id"].tolist(), table["symbol"].tolist(), strict=True),
                    to_us(table["available_time"]).tolist(),
                    strict=True,
                )
            )
            watermark = POLICY.lifecycle.paper_watermark_hours * US_PER_HOUR
            visible = announced + 1
            keys = zip(frame["notice_id"].tolist(), frame["symbol"].tolist(), strict=True)
            for row, key in enumerate(keys):
                available = lookup.get(key)
                if available is not None:
                    visible[row] = max(int(visible[row]), available - watermark)
            visible.flags.writeable = False
            self._visible = visible
        return self._visible

    def capacity_array(self, name: str) -> np.ndarray:
        """The whole preallocated file of ``name``, memory-mapped read-only."""

        if name not in ARRAYS:
            raise KeyError(f"unknown array {name!r}")
        path = self.layout / f"{name}.npy"
        if path.is_symlink() or not path.is_file():
            raise GenerationError(f"{path} is missing or not a regular file")
        array = np.load(path, mmap_mode="r", allow_pickle=False)
        dtype = np.bool_ if name == "traded" else np.float64
        if array.dtype != dtype or array.shape != self.capacity:
            raise GenerationError(f"{path} is {array.dtype} {array.shape}, not {self.capacity}")
        return array

    def array(self, name: str) -> np.ndarray:
        if name not in self._arrays:
            rows, width = len(self.hours_us), len(self.symbols)
            self._arrays[name] = self.capacity_array(name)[:rows, :width]
        return self._arrays[name]

    def table(self, name: str) -> pd.DataFrame:
        if name not in self._tables:
            self._tables[name] = pd.read_parquet(self.root / self.manifest["tables"][name]["file"])
        return self._tables[name]


def _check_forward_files(frozen: _Forward) -> None:
    """The arrays exist at their capacity shape, the tables at their recorded sizes, and the log."""

    for name in ARRAYS:
        frozen.capacity_array(name)
    for name, entry in frozen.manifest["tables"].items():
        path = frozen.root / entry["file"]
        if path.is_symlink() or not path.is_file():
            raise GenerationError(f"forward table {name}: {path} is missing")
        if path.stat().st_size != entry["bytes"]:
            raise GenerationError(f"forward table {name}: {path} is not {entry['bytes']} bytes")
    if not (frozen.root / APPEND_LOG).is_file():
        raise GenerationError(f"{frozen.root} has no {APPEND_LOG}")


def _hour_rows(start: pd.Timestamp, value: object) -> int:
    return int((parse_time(value) - start) // pd.Timedelta(hours=1))  # type: ignore[arg-type]


def _empty_cells(arrays: Mapping[str, np.ndarray], names, rows: slice, cols: slice) -> bool:
    for name in names:
        block = np.asarray(arrays[name][rows, cols])
        if name == "traded" and block.any():
            return False
        if name != "traded" and not np.isnan(block).all():
            return False
    return True


def verify_forward(frozen: _Forward, *, deep: bool) -> list[dict]:
    """Check a forward store against its append log; return the committed entries.

    The log's first ``appendlog.entries`` entries must chain to the manifest's head. The seed binds
    the base generation, the seeded rows and columns and their symbols; each append continues the
    rows, the OI rows and the symbols exactly where the one before stopped. Every appended bar row
    and OI row must hash to its logged digest, every cell of a column added later must be empty in
    the rows committed before it, every segment file and every table file must hash to its record,
    and the manifest must say what the last entry says. ``deep`` also re-hashes the seeded region
    (the whole base generation, about 2 GB on real data). Raises ``GenerationError``.
    """

    manifest, root = frozen.manifest, frozen.root
    try:
        chain = hashchain.read_chain(root / APPEND_LOG, limit=manifest["appendlog"]["entries"])
    except hashchain.ChainError as error:
        raise GenerationError(f"the append log does not verify: {error}") from error
    if hashchain.head(chain) != manifest["appendlog"]["head"]:
        raise GenerationError("the manifest's append-log head is not the log's")
    seed, appends = chain[0], chain[1:]
    if seed.get("kind") != "seed" or seed.get("base") != manifest["base"]:
        raise GenerationError("the append log does not open with the seed of this base")
    if seed.get("start") != manifest["start"]:
        raise GenerationError("the seed's start is not the manifest's")
    for key in (
        "oi_scope",
        "notice_availability_classification",
        "unobserved_trade_data_classification",
        "contract_identity_classification",
        "inactive_funding_domain_classification",
    ):
        if manifest.get(key) != seed.get(key):
            raise GenerationError("forward metadata differs from the immutable seed: " + key)
    symbols = list(seed["symbols"])
    seed_rows, seed_oi, seed_width = seed["rows"], seed["oi_rows"], seed["width"]
    if len(symbols) != seed_width:
        raise GenerationError("the seed's symbols are not its width")
    arrays = {name: frozen.capacity_array(name) for name in ARRAYS}
    capacity_rows, capacity_width = frozen.capacity
    rows_done, oi_done = seed_rows, seed_oi
    bar_spans: list[tuple[int, int, int]] = [(0, seed_rows, seed_width)]
    oi_spans: list[tuple[int, int, int]] = [(0, seed_oi, seed_width)]
    last = seed
    for entry in appends:
        where = f"append-log entry {entry['seq']}"
        if entry.get("kind") != "append":
            raise GenerationError(f"{where} is not an append")
        first, stop = entry["rows"]
        oi_first, oi_stop = entry["oi_rows"]
        if first != rows_done or stop < first or oi_first != oi_done or oi_stop < oi_first:
            raise GenerationError(f"{where} does not continue the rows where the last one stopped")
        symbols.extend(entry["symbols_added"])
        width = len(symbols)
        if entry["width"] != width or width > capacity_width or stop > capacity_rows:
            raise GenerationError(f"{where} width or rows do not fit the store")
        if len(entry["bars"]) != stop - first or len(entry["oi"]) != oi_stop - oi_first:
            raise GenerationError(f"{where} does not digest every row it appended")
        for row, expected in zip(range(first, stop), entry["bars"], strict=True):
            if row_digest(arrays, BAR_ARRAYS, row, width) != expected:
                raise GenerationError(f"{where}: bar row {row} changed after it was committed")
        for row, expected in zip(range(oi_first, oi_stop), entry["oi"], strict=True):
            if row_digest(arrays, OI_ARRAYS, row, width) != expected:
                raise GenerationError(f"{where}: OI row {row} changed after it was committed")
        bar_spans.append((first, stop, width))
        oi_spans.append((oi_first, oi_stop, width))
        rows_done, oi_done, last = stop, oi_stop, entry
    rows, width = manifest["shape"]
    start = frozen.start
    if rows_done != rows or oi_done != _hour_rows(start, manifest["oi_end"]):
        raise GenerationError("the manifest's rows are not the rows the log committed")
    if symbols != manifest["symbols"]:
        raise GenerationError("the manifest's symbols are not the log's")
    for key in ("funding_end", "membership_through"):
        if last.get(key) != manifest[key]:
            raise GenerationError(f"the manifest's {key} is not the last entry's")
    if last.get("dropped_total", {}) != manifest["dropped"]:
        raise GenerationError("the manifest's dropped counts are not the last entry's")
    checkpoint = -1 if deep else int(last.get("checkpoint", -1))
    for entry in appends:
        if entry["seq"] > checkpoint:
            _check_segment(root, entry)
    shas = {name: entry["sha256"] for name, entry in manifest["tables"].items()}
    if last.get("tables") != shas:
        raise GenerationError("the manifest's tables are not the last entry's")
    for name, entry in manifest["tables"].items():
        if sha256_file(root / entry["file"]) != entry["sha256"]:
            raise GenerationError(f"forward table {name} changed after it was committed")
    for names, spans in ((BAR_ARRAYS, bar_spans), (OI_ARRAYS, oi_spans)):
        for first, stop, span_width in spans:
            if span_width < width and stop > first:
                if not _empty_cells(arrays, names, slice(first, stop), slice(span_width, width)):
                    raise GenerationError(
                        f"rows {first}..{stop} hold data in a column added after they were "
                        "committed"
                    )
    _check_table_proofs(frozen, chain, deep=deep)
    if deep:
        if region_digest(arrays, BAR_ARRAYS, seed_rows, seed_width) != seed["bars_sha256"]:
            raise GenerationError("the seeded bar rows changed after the seed")
        if region_digest(arrays, OI_ARRAYS, seed_oi, seed_width) != seed["oi_sha256"]:
            raise GenerationError("the seeded OI rows changed after the seed")
    return chain


def _check_segment(root: Path, entry: Mapping[str, Any]) -> None:
    segment = entry["segment"]
    if segment is None:
        return
    where = f"append-log entry {entry['seq']}"
    base = root / _relative(segment["path"], f"{where} segment")
    for name, sha in segment["files"].items():
        path = base / _relative(name, f"{where} segment file")
        if path.is_symlink() or not path.is_file() or sha256_file(path) != sha:
            raise GenerationError(f"{where}: segment file {name} is missing or changed")


def segment_rows(root: Path, entry: Mapping[str, Any], name: str) -> pd.DataFrame | None:
    """The rows of table ``name`` an append entry added, from its segment (canonical columns),
    or None when it added none."""

    segment = entry.get("segment")
    if not segment or f"{name}.parquet" not in segment["files"]:
        return None
    frame = pd.read_parquet(Path(root) / segment["path"] / f"{name}.parquet")
    return frame.drop(columns=["available_time"]) if name == "funding" else frame


def _table_step(
    name: str,
    after: pd.DataFrame,
    added: pd.DataFrame | None,
    before: Mapping[str, Any],
    where: str,
) -> pd.DataFrame:
    """The version of table ``name`` before an append, from the version after it and the rows the
    append added: they must be in it unchanged, and the rest must be the previous version
    exactly (its row count and digest)."""

    if added is None or not len(added):
        previous = after
    else:
        key = list(FORWARD_TABLE_KEYS[name])
        inside = pd.MultiIndex.from_frame(after[key]).isin(pd.MultiIndex.from_frame(added[key]))
        selected = after[inside]
        if len(selected) != len(added) or table_digest(name, selected) != table_digest(
            name, added[list(after.columns)]
        ):
            raise GenerationError(f"{where}: the rows it added to {name} are not in the table")
        previous = after[~inside]
    if len(previous) != before["rows"] or table_digest(name, previous) != before["digest"]:
        raise GenerationError(
            f"{where}: a committed row of {name} changed, vanished or appeared (the table is not "
            "the previous version plus the rows the append added)"
        )
    return previous


def _check_table_proofs(
    frozen: _Forward, chain: Sequence[Mapping[str, Any]], *, deep: bool
) -> None:
    """The append-only proof of every forward table. A table the last append changed must match
    that entry's proof, and taking off the rows the append added (from its segment) must give the
    version before it, by row count and digest; a table it did not change must keep its proof.
    ``deep`` walks every table back to the seed, append by append."""

    root = frozen.root
    proofs = [entry.get("tables_proof") for entry in chain]
    if any(not isinstance(proof, dict) or set(proof) != set(FORWARD_TABLES) for proof in proofs):
        raise GenerationError("an append-log entry has no proof for every forward table")
    for name in FORWARD_TABLES:
        changed = len(chain) == 1 or chain[-1]["tables"][name] != chain[-2]["tables"][name]
        if not (deep or changed):
            if proofs[-1][name] != proofs[-2][name]:
                raise GenerationError(f"forward table {name}: its proof changed, its file did not")
            continue
        current = frozen.table(name)
        latest = proofs[-1][name]
        if len(current) != latest["rows"] or table_digest(name, current) != latest["digest"]:
            raise GenerationError(f"forward table {name} is not the last entry's proof")
        last_step = len(chain) - 1
        for seq in range(last_step, 0 if deep else last_step - 1, -1):
            if seq < 1:
                break
            current = _table_step(
                name,
                current,
                segment_rows(root, chain[seq], name),
                proofs[seq - 1][name],
                f"append-log entry {seq}",
            )


def open_forward(
    root: Path, *, verify: bool | str = APPENDLOG, expected_id: str | None = None
) -> _Forward:
    """A forward store's frozen view (see ``CausalStore.open``)."""

    root = Path(root)
    manifest, store_id = read_forward_manifest(root)
    if expected_id is not None and expected_id != store_id:
        raise GenerationError(f"forward manifest id {store_id} is not the expected {expected_id}")
    frozen = _Forward(root, manifest, store_id)
    _check_forward_files(frozen)
    if verify:
        verify_forward(frozen, deep=verify is True)
    return frozen


# --------------------------------------------------------------------------------------------------
# the store


def _count(value: object, name: str, cap: int) -> int:
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise TypeError(f"{name} must be an integer, got {value!r}")
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {value}")
    if value > cap:
        raise LookbackError(
            f"{name}={value} reaches back further than the lookback cap of {cap} {name} "
            "(R-FIXED-LOOKBACK): ask for at most that"
        )
    return int(value)


class CausalStore:
    """Causal access to one frozen generation or IS mount. Build with ``CausalStore.open``."""

    def __init__(self, frozen: _Frozen, transform: StoreTransform | None = None) -> None:
        self._frozen = frozen
        self._transform = transform
        self._shift_us = 0
        self._alias: dict[str, str] = {}
        self._base: dict[str, str] = {}
        self._derived: dict[str, object] = {}
        if transform is None:
            return
        if transform.shift is not None:
            self._shift_us = int(transform.shift.value // 1000)
        if transform.rename is not None:
            names = frozen.exposure()[-1]
            missing = sorted(names - set(transform.rename))
            if missing:
                raise ValueError(
                    f"the rename must map every symbol name the store can return; missing {missing}"
                )
            # Keys beyond this store's names are ignored: a generation's mapping serves its mounts.
            self._alias = {old: new for old, new in transform.rename.items() if old in names}
            self._base = {new: old for old, new in self._alias.items()}

    @classmethod
    def open(
        cls,
        root: Path,
        *,
        verify: bool | Literal["appendlog"] = True,
        expected_id: str | None = None,
        kind: str | None = None,
    ) -> CausalStore:
        """Open a frozen directory. Either way the manifest must be canonical, its id anchored to
        the directory name (``<id>``, ``is-<id>``) or to ``expected_id``, and the inventory and
        sizes exactly the manifest's; ``verify`` (the default) also re-hashes every file, and
        ``verify=False`` skips only that hashing. ``kind`` (``generation`` or ``mount``) also
        requires the manifest to be of that kind.

        A forward store (ruling R-FORWARD-STORE) opens only when asked for: ``kind="forward"`` or
        ``verify="appendlog"``, through ``open_forward``. ``verify="appendlog"`` checks its append
        log and every row and table appended since the seed, ``verify=True`` also re-hashes the
        seeded region and every segment and walks every table back to the seed, and
        ``verify=False`` checks the manifest and the files' presence only. Without it, a forward
        manifest is refused like any other that is not a frozen one."""

        root = Path(root)
        if verify not in (True, False, APPENDLOG):
            raise ValueError(f"verify must be True, False or {APPENDLOG!r}, not {verify!r}")
        if kind not in (None, *KINDS, FORWARD_KIND):
            raise ValueError(f"kind must be one of {(*KINDS, FORWARD_KIND)}, not {kind!r}")
        if verify == APPENDLOG or kind == FORWARD_KIND:
            return cls(open_forward(root, verify=verify, expected_id=expected_id))
        if verify:
            manifest = verify_root(root, expected_id=expected_id)
            store_id = manifest.pop("id")
        else:
            manifest, store_id = read_manifest(root)
            _anchor(root, manifest["kind"], store_id, expected_id)
            check_inventory(root, manifest)
        if kind is not None and manifest["kind"] != kind:
            raise GenerationError(f"{root} is a {manifest['kind']}, not a {kind}")
        return cls(_Frozen(root, manifest, store_id))

    def __repr__(self) -> str:
        frozen = self._frozen
        changed = "" if self._transform is None else ", transformed"
        return (
            f"CausalStore({frozen.kind} {frozen.id[:12]}, {len(frozen.hours_us)}h x "
            f"{len(frozen.symbols)} symbols, horizon {self.end}{changed})"
        )

    # -- identity --------------------------------------------------------------------------------

    @property
    def root(self) -> Path:
        return self._frozen.root

    @property
    def id(self) -> str:
        return self._frozen.id

    @property
    def kind(self) -> str:
        return self._frozen.kind

    @property
    def manifest(self) -> Mapping[str, object]:
        return types.MappingProxyType(copy.deepcopy(self._frozen.manifest))

    @property
    def transform(self) -> StoreTransform | None:
        return self._transform

    @property
    def symbols(self) -> tuple[str, ...]:
        """The store's symbols, in the arrays' column order (renamed when transformed)."""

        return tuple(self._name(symbol) for symbol in self._frozen.symbols)

    @property
    def names(self) -> frozenset[str]:
        """Every symbol name a causal answer can hold: the symbols plus noticed names."""

        return frozenset(self._name(name) for name in self._frozen.exposure()[-1])

    @property
    def benchmarks(self) -> Mapping[str, str]:
        return types.MappingProxyType(
            {role: self._name(symbol) for role, symbol in self._frozen.benchmarks.items()}
        )

    @property
    def hours(self) -> pd.DatetimeIndex:
        return times(self._frozen.hours_us + self._shift_us)

    @property
    def weeks(self) -> pd.DatetimeIndex:
        """The Mondays of the grid: the weeks ``membership`` answers for."""

        return times(self._frozen.weeks_us + self._shift_us)

    @property
    def start(self) -> pd.Timestamp:
        return self._shifted(self._frozen.start)

    @property
    def end(self) -> pd.Timestamp:
        """The horizon: every request must be before it (a mount's ``end`` is its cut)."""

        return self._shifted(self._frozen.end)

    @property
    def cut(self) -> pd.Timestamp | None:
        return None if self._frozen.cut is None else self._shifted(self._frozen.cut)

    def _shifted(self, value: pd.Timestamp) -> pd.Timestamp:
        return value + pd.Timedelta(microseconds=self._shift_us)

    def _name(self, symbol: str) -> str:
        return self._alias.get(symbol, symbol) if self._alias else symbol

    # -- request checks --------------------------------------------------------------------------

    def _decision(self, t0: object) -> int:
        """``t0`` in the files' time (µs), refused unless it is a whole UTC hour before the
        horizon."""

        if not isinstance(t0, pd.Timestamp):
            raise TypeError(f"t0 must be a pandas Timestamp, got {type(t0).__name__}: {t0!r}")
        if t0.tzinfo is None:
            raise ValueError(f"t0 {t0} is naive; decision times are UTC")
        if t0.value % (US_PER_HOUR * 1000):
            raise ValueError(f"t0 {t0} is not a whole hour")
        base = t0.value // 1000 - self._shift_us
        if base >= self._frozen.horizon_us:
            raise CausalityError(
                f"t0 {t0.tz_convert('UTC')} is at or after this {self.kind}'s horizon {self.end}: "
                "it serves only decisions before it"
            )
        return int(base)

    def _requested(self, base_t0: int, symbols: object) -> tuple[list[str], list[str]]:
        """``symbols`` as a list, and their names in the files; each must be exposed at ``t0``."""

        if isinstance(symbols, (str, bytes)) or not isinstance(symbols, Iterable):
            raise TypeError(f"symbols must be a sequence of symbol names, got {symbols!r}")
        names = list(symbols)
        for name in names:
            if not isinstance(name, str):
                raise TypeError(f"symbols must be names (str), got {name!r}")
        if len(set(names)) != len(names):
            raise ValueError(f"symbols names a symbol twice: {names}")
        exposed = self._frozen.exposed(base_t0)
        base_names = []
        for name in names:
            base = self._base.get(name) if self._alias else name
            if base is None or base not in exposed:
                raise CausalityError(
                    f"{name!r} is not exposed at {self._label(base_t0)}: a store serves the "
                    "universe, past members, symbols named by a notice so far and the benchmarks"
                )
            base_names.append(base)
        return names, base_names

    def _label(self, base_us: int) -> pd.Timestamp:
        return pd.Timestamp(base_us + self._shift_us, unit="us", tz="UTC")

    def _week(self, base_t0: int) -> None:
        weeks = self._frozen.weeks_us
        position = int(np.searchsorted(weeks, base_t0))
        if position == len(weeks) or weeks[position] != base_t0:
            raise ValueError(f"{self._label(base_t0)} is not a week (a Monday) of this store")

    def _wide(self, values: np.ndarray, rows_us: np.ndarray, index: str, names: list[str]):
        frame = pd.DataFrame(
            values,
            index=times(rows_us + self._shift_us, name=index),
            columns=pd.Index(names, dtype="str", name="symbol"),
        )
        return frame

    def _window(self, last_us: int, count: int) -> tuple[np.ndarray, int, int]:
        """The ``count`` whole hours ending at ``last_us`` (files' time, µs), and the rows
        ``[begin, stop)`` of the files' grid among them -- the last ones; the hours before the
        grid's first are padding."""

        hours_us = last_us - np.arange(count - 1, -1, -1, dtype=np.int64) * US_PER_HOUR
        grid = self._frozen.hours_us
        begin = int(np.searchsorted(grid, hours_us[0], side="left"))
        stop = int(np.searchsorted(grid, last_us, side="right"))
        return hours_us, begin, stop

    def _padded(self, values: np.ndarray, count: int) -> np.ndarray:
        """``values`` below enough NaN rows to make ``count`` rows."""

        missing = count - len(values)
        if missing == 0:
            return values
        return np.vstack([np.full((missing, values.shape[1]), np.nan), values])

    # -- causal answers ----------------------------------------------------------------------------

    def bars(self, field: str, t0: pd.Timestamp, hours: int, symbols) -> pd.DataFrame:
        """One bar field, wide: exactly ``hours`` rows, the hours ``t0 - hours h`` to ``t0 - 1h``
        (the last bar opened before ``t0``), one column per symbol in the order given; NaN where
        there is no bar, before the data start included. At most ``max_lookback_hours``."""

        if field not in BAR_FIELDS:
            raise ValueError(f"unknown bar field {field!r}; fields: {', '.join(BAR_FIELDS)}")
        count = _count(hours, "hours", POLICY.runtime.max_lookback_hours)
        base_t0 = self._decision(t0)
        names, base_names = self._requested(base_t0, symbols)
        hours_us, begin, stop = self._window(base_t0 - US_PER_HOUR, count)
        values = self._frozen.block(f"bars/{field}", begin, stop, base_names)
        values = self._bar_values(field, values, begin, stop, base_names)
        return self._wide(self._padded(values, count), hours_us, "open_time", names)

    def open_interest(self, field: str, t0: pd.Timestamp, hours: int, symbols) -> pd.DataFrame:
        """One OI field, wide: exactly ``hours`` rows, the buckets ending at the last one
        available before ``t0`` (``hour + 1h + lag < t0``); NaN where a bucket has no
        observation, before the data start included. At most ``max_lookback_hours``."""

        if field not in OI_FIELDS:
            raise ValueError(f"unknown OI field {field!r}; fields: {', '.join(OI_FIELDS)}")
        count = _count(hours, "hours", POLICY.runtime.max_lookback_hours)
        base_t0 = self._decision(t0)
        names, base_names = self._requested(base_t0, symbols)
        bound = base_t0 - US_PER_HOUR - self._frozen.lag_us  # bucket h is served iff h < bound
        last = (bound - 1) // US_PER_HOUR * US_PER_HOUR  # the last whole hour before the bound
        hours_us, begin, stop = self._window(last, count)
        values = self._frozen.block(f"oi/{field}", begin, stop, base_names)
        values = self._oi_values(field, values, begin, stop, base_names)
        return self._wide(self._padded(values, count), hours_us, "hour", names)

    def benchmark(self, role: str, field: str, t0: pd.Timestamp, hours: int) -> pd.Series:
        """``bars(field, t0, hours, [the role's symbol])`` as a series named by the role."""

        if role not in BENCHMARKS:
            raise ValueError(f"unknown benchmark role {role!r}; roles: {', '.join(BENCHMARKS)}")
        symbol = self.benchmarks[role]
        return self.bars(field, t0, hours, [symbol])[symbol].rename(role)

    def funding(self, t0: pd.Timestamp, days: int, symbols) -> pd.DataFrame:
        """Funding events of ``symbols`` with ``t0 - days <= funding_time < t0``, long, ordered by
        time and then by the order the symbols were given. At most ``max_lookback_days``."""

        count = _count(days, "days", POLICY.runtime.max_lookback_days)
        base_t0 = self._decision(t0)
        _, base_names = self._requested(base_t0, symbols)
        rows = self._frozen.funding_rows(base_t0 - count * US_PER_DAY, base_t0, base_names)
        stamps, names, _, frame = self._frozen.funding()
        rate, mark = self._funding_values()
        return pd.DataFrame(
            {
                "funding_time": times(stamps[rows] + self._shift_us),
                "symbol": pd.array([self._name(s) for s in names[rows]], dtype="str"),
                "rate": rate[rows],
                "mark_price": mark[rows],
                "interval_hours": frame["interval_hours"].to_numpy(dtype=np.float64)[rows],
            }
        )

    def membership(self, t0: pd.Timestamp) -> tuple[Member, ...]:
        """The universe of week ``t0`` in rank order (empty for a week without members)."""

        base_t0 = self._decision(t0)
        self._week(base_t0)
        weeks, symbols, ranks, volumes = self._membership_values()
        a = int(np.searchsorted(weeks, base_t0, side="left"))
        b = int(np.searchsorted(weeks, base_t0, side="right"))
        return tuple(
            Member(self._name(str(symbols[i])), int(ranks[i]), float(volumes[i]))
            for i in range(a, b)
        )

    def membership_history(self, t0: pd.Timestamp, weeks: int) -> pd.DataFrame:
        """The membership of the last ``weeks`` weeks, ``t0`` included, long, in (week, rank)
        order. At most ``max_lookback_weeks``."""

        count = _count(weeks, "weeks", POLICY.runtime.max_lookback_weeks)
        base_t0 = self._decision(t0)
        self._week(base_t0)
        stamps, symbols, ranks, volumes = self._membership_values()
        a = int(np.searchsorted(stamps, base_t0 - (count - 1) * US_PER_WEEK, side="left"))
        b = int(np.searchsorted(stamps, base_t0, side="right"))
        return pd.DataFrame(
            {
                "week": times(stamps[a:b] + self._shift_us),
                "symbol": pd.array([self._name(str(s)) for s in symbols[a:b]], dtype="str"),
                "rank": ranks[a:b].copy(),
                "median_quote_volume": volumes[a:b].copy(),
            }
        )

    def notices(self, t0: pd.Timestamp) -> pd.DataFrame:
        """Notices announced in the last ``notices_window_weeks`` weeks before ``t0``
        (``t0 - window <= announced_at < t0``): ``notice_id, symbol, kind, announced_at,
        settlement_at``, in announcement order."""

        base_t0 = self._decision(t0)
        announced, frame = self._frozen.notices()
        window = POLICY.runtime.notices_window_weeks * US_PER_WEEK
        first = int(np.searchsorted(announced, base_t0 - window, side="left"))
        last = int(np.searchsorted(announced, base_t0, side="left"))
        visible = self._frozen.notice_visible_from()[first:last] <= base_t0
        rows = frame.iloc[first:last][visible].reset_index(drop=True).copy()
        if self._transform is None:
            return rows
        shift = pd.Timedelta(microseconds=self._shift_us)
        rows["notice_id"] = pd.array(
            [self._notice_id(n) for n in rows["notice_id"].tolist()], dtype="str"
        )
        rows["symbol"] = pd.array([self._name(s) for s in rows["symbol"].tolist()], dtype="str")
        rows["announced_at"] = rows["announced_at"] + shift
        rows["settlement_at"] = rows["settlement_at"] + shift
        return rows

    def exposed_symbols(self, t0: pd.Timestamp) -> frozenset[str]:
        """The universe, every past member, every symbol a notice has named, and the
        benchmarks: the only symbols a request at ``t0`` may name."""

        return frozenset(self._name(s) for s in self._frozen.exposed(self._decision(t0)))

    # -- transforms --------------------------------------------------------------------------------

    def with_transform(self, transform: StoreTransform) -> CausalStore:
        """This store, answering through ``transform``. The files are not touched."""

        if not isinstance(transform, StoreTransform):
            raise TypeError(f"expected a StoreTransform, got {type(transform).__name__}")
        if self._transform is not None:
            raise ValueError("this store is already transformed: put every change in one transform")
        return CausalStore(self._frozen, transform)

    def _corrupt_us(self) -> int | None:
        transform = self._transform
        if transform is None or transform.corrupt_after is None:
            return None
        return instant_us(transform.corrupt_after) - self._shift_us

    def _bar_values(self, field, values, begin, stop, names) -> np.ndarray:
        transform = self._transform
        if transform is None:
            return values
        stamps = self._frozen.hours_us[begin:stop]
        labels = self._frozen.labels(names)[None, :]
        corrupt = self._corrupt_us()
        if corrupt is not None:
            hidden = stamps >= corrupt  # bars that had not closed by the cut
            if hidden.any():
                seed, stream = transform.corrupt_seed, f"bars/{field}"
                values[hidden] *= _corruption(seed, stream, stamps[hidden][:, None], labels)
        if transform.perturb_sigma > 0 and field in PRICE_FIELDS:
            noise = _normal(transform.perturb_seed, stamps[:, None], labels)
            values *= 1.0 + transform.perturb_sigma * noise
        if field in PRICE_FIELDS and transform.price_scale != 1.0:
            values *= transform.price_scale
        if field in BASE_VOLUME_FIELDS and transform.volume_scale != 1.0:
            values *= transform.volume_scale
        return values

    def _oi_values(self, field, values, begin, stop, names) -> np.ndarray:
        transform = self._transform
        if transform is None:
            return values
        corrupt = self._corrupt_us()
        if corrupt is not None:
            stamps = self._frozen.hours_us[begin:stop]
            hidden = stamps + US_PER_HOUR + self._frozen.lag_us >= corrupt  # not yet available
            if hidden.any():
                seed, labels = transform.corrupt_seed, self._frozen.labels(names)[None, :]
                values[hidden] *= _corruption(seed, f"oi/{field}", stamps[hidden][:, None], labels)
        if field == "oi" and transform.volume_scale != 1.0:
            values *= transform.volume_scale
        return values

    def _funding_values(self) -> tuple[np.ndarray, np.ndarray]:
        """Funding rates and marks, transformed (computed once per store)."""

        if "funding" not in self._derived:
            stamps, symbols, _, frame = self._frozen.funding()
            rate = frame["rate"].to_numpy(dtype=np.float64, copy=True)
            mark = frame["mark_price"].to_numpy(dtype=np.float64, copy=True)
            transform = self._transform
            corrupt = self._corrupt_us()
            if corrupt is not None:
                hidden = np.flatnonzero(stamps >= corrupt)
                names, which = np.unique(symbols[hidden], return_inverse=True)
                labels = self._frozen.labels(names.tolist())[which]
                seed = transform.corrupt_seed
                rate[hidden] *= _corruption(seed, "funding/rate", stamps[hidden], labels)
                mark[hidden] *= _corruption(seed, "funding/mark_price", stamps[hidden], labels)
            if transform is not None and transform.price_scale != 1.0:
                mark *= transform.price_scale
            self._derived["funding"] = (rate, mark)
        return self._derived["funding"]

    def _membership_values(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Membership columns, transformed: a corrupted week has its volumes scaled by noise and
        its symbols shuffled across its ranks."""

        if "membership" not in self._derived:
            weeks, symbols, ranks, volumes = self._frozen.membership()
            corrupt = self._corrupt_us()
            if corrupt is not None:
                symbols, volumes = symbols.copy(), volumes.copy()
                seed = self._transform.corrupt_seed
                for week in np.unique(weeks[weeks > corrupt]):
                    rows = np.flatnonzero(weeks == week)  # in rank order
                    stamps, ranks_here = weeks[rows], ranks[rows]
                    stream = "membership/median_quote_volume"
                    volumes[rows] *= _corruption(seed, stream, stamps, ranks_here)
                    shuffle = _unit(seed, "membership/order", stamps, ranks_here)
                    symbols[rows] = symbols[rows][np.argsort(shuffle, kind="stable")]
            self._derived["membership"] = (weeks, symbols, ranks, volumes)
        return self._derived["membership"]

    def _notice_id(self, notice_id: str) -> str:
        """An adjudicated id ``adj-<SYMBOL>-<YYYYMMDDHHMM>`` follows the rename and the shift."""

        match = _ADJUDICATED.fullmatch(notice_id)
        if match is None:
            return notice_id
        symbol, stamp = match.groups()
        moved = pd.Timestamp(stamp, tz="UTC") + pd.Timedelta(microseconds=self._shift_us)
        return f"adj-{self._name(symbol)}-{moved:%Y%m%d%H%M}"

    # -- organizer-only raw access ---------------------------------------------------------------

    def _untransformed(self, accessor: str) -> None:
        if self._transform is not None:
            raise RuntimeError(
                f"{accessor} serves the frozen files only; this store has a transform"
            )

    def raw_array(self, name: str) -> np.ndarray:
        """The read-only memory map of ``bars/<field>``, ``traded`` or ``oi/<field>``, the whole
        grid: NOT causal. Organizer code only (``simulation.load_market``). For a forward store,
        the committed rows and columns of the preallocated file; its OI rows from the manifest's
        ``oi_end`` on are not committed yet (a writer may be filling them)."""

        self._untransformed("raw_array")
        if name not in ARRAYS:
            raise KeyError(f"unknown array {name!r}; arrays: {', '.join(ARRAYS)}")
        return self._frozen.array(name)

    def raw_table(self, name: str) -> pd.DataFrame:
        """A copy of a frozen table, every row: NOT causal. Organizer code only."""

        self._untransformed("raw_table")
        if name not in self._frozen.tables():
            raise KeyError(f"no table {name!r} here; tables: {', '.join(self._frozen.tables())}")
        return self._frozen.table(name).copy()


__all__ = [
    "APPENDLOG",
    "APPEND_LOG",
    "ARRAYS",
    "BAR_ARRAYS",
    "BENCHMARKS",
    "CORRUPTION_RANGE",
    "FORWARD_KIND",
    "FORWARD_SCHEMA",
    "FORWARD_TABLES",
    "FORWARD_TABLE_KEYS",
    "MANIFEST",
    "MOUNT_PREFIX",
    "MOUNT_TABLES",
    "OI_ARRAYS",
    "SCHEMA",
    "TABLES",
    "CausalStore",
    "CausalityError",
    "GenerationError",
    "LookbackError",
    "StoreTransform",
    "canonical_json",
    "check_inventory",
    "expected_files",
    "format_time",
    "open_forward",
    "parse_time",
    "read_forward_manifest",
    "read_manifest",
    "region_digest",
    "row_digest",
    "segment_rows",
    "table_digest",
    "sha256_file",
    "verify_forward",
    "verify_root",
]
