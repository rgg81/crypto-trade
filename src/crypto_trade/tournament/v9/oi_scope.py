"""Full-history OI acquisition coverage for the exact canonical exposure surface.

Scope is an organizer data-access bound. It never depends on a strategy, outcome,
current survivor list or first exposure date. Missing listed archives fail closed.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
from pathlib import Path

import pandas as pd
import pyarrow as pa

from .acquire.archives import ArchiveKey, _parse_checksum, _read_adoption_input
from .artifacts import atomic_json, canonical, digest
from .lifecycle import life_ticker, read_settlements, split_lives
from .policy import policy_sha256
from .store import BENCHMARKS, sha256_file
from .windows import utc

KIND = "metrics_daily"
PLAN_SCHEMA = "top40-v9-oi-scope-plan-v1"
RECEIPT_SCHEMA = "top40-v9-oi-scope-receipt-v1"
METADATA_SCHEMA = "top40-v9-oi-coverage-v1"
RECEIPT_NAME = "oi_scope.json"
INPUTS = ("bars_1h", "membership", "notices")
_SHA = re.compile(r"[0-9a-f]{64}\Z")


class OIScopeError(ValueError):
    pass


def _window(start, end):
    lo, hi = utc(start), utc(end)
    if hi <= lo or lo != lo.floor("h") or hi != hi.floor("h"):
        raise OIScopeError("OI coverage needs an increasing whole-hour window")
    return lo, hi


def exposure_symbols(frames, *, start, end):
    lo, hi = _window(start, end)
    bars = frames["bars_1h"]
    present = set(bars.loc[(bars["open_time"] >= lo) & (bars["open_time"] < hi), "symbol"])
    # Retain every canonical membership/notice name, including carried earlier membership.
    reachable = set(frames["membership"]["symbol"]) | set(frames["notices"]["symbol"])
    reachable |= set(BENCHMARKS.values())
    return sorted(str(symbol) for symbol in present & reachable)


def _frames(canonical_dir):
    return {
        name: pd.read_parquet(
            Path(canonical_dir) / (name + ".parquet"),
            columns=["symbol", "open_time"] if name == "bars_1h" else ["symbol"],
        )
        for name in INPUTS
    }


def _real(path):
    absolute = Path(os.path.abspath(path))
    if absolute.resolve() != absolute:
        raise OIScopeError("OI scope inputs and outputs must use real paths")
    return absolute


def _catalog_keys(catalog, symbols, start, end):
    lo, hi = _window(start, end)
    first = (lo.floor("D") - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    last = (hi - pd.Timedelta(microseconds=1)).strftime("%Y-%m-%d")
    payload = json.loads(Path(catalog).read_bytes())
    if (
        not isinstance(payload, dict)
        or payload.get("kind") != KIND
        or not isinstance(payload.get("symbols"), dict)
        or not isinstance(payload.get("keys"), list)
        or not isinstance(payload.get("start"), str)
        or payload["start"] > first
        or not isinstance(payload.get("end"), str)
        or payload["end"] < last
    ):
        raise OIScopeError("fresh OI catalog must cover the full window and prior-day boundary")
    wanted = set(symbols)
    actual = set()
    for raw in payload["keys"]:
        if isinstance(raw, dict):
            if raw.get("symbol") not in wanted:
                continue
            key = ArchiveKey(**raw)
        elif isinstance(raw, str):
            parts = raw.split("/")
            if len(parts) != 3 or parts[1] not in wanted:
                continue
            key = ArchiveKey.parse(raw)
        else:
            raise OIScopeError("invalid fresh OI catalog key")
        if key.kind != KIND:
            raise OIScopeError("fresh OI catalog contains another archive kind")
        if first <= key.period <= last:
            actual.add(key)
    expected = set()
    for symbol in sorted(wanted):
        entry = payload["symbols"].get(symbol)
        if not isinstance(entry, dict):
            raise OIScopeError("fresh OI catalog did not independently list every acquired symbol")
        if entry.get("unverifiable") or entry.get("orphan_checksums"):
            raise OIScopeError("fresh OI catalog contains unresolved checksum listings")
        a, b = entry.get("first"), entry.get("last")
        if a is None and b is None:
            if entry.get("listed") != 0:
                raise OIScopeError("fresh OI catalog has inconsistent unlisted-symbol evidence")
            continue
        if not isinstance(a, str) or not isinstance(b, str) or a > b:
            raise OIScopeError("fresh OI catalog has invalid listing bounds")
        days = {
            day.strftime("%Y-%m-%d") for day in pd.date_range(max(first, a), min(last, b), freq="D")
        }
        for gap_start, gap_end in entry.get("gaps", []):
            days.difference_update(
                day.strftime("%Y-%m-%d") for day in pd.date_range(gap_start, gap_end, freq="D")
            )
        expected.update(ArchiveKey(KIND, symbol, day) for day in days)
    if actual != expected:
        raise OIScopeError("fresh OI catalog key list does not match its independently listed days")
    return sorted(expected)


def plan_scope(canonical_dir, catalog, *, start, end, symbols=None, frames=None):
    canonical_dir, catalog = _real(canonical_dir), _real(catalog)
    for name in (*[item + ".parquet" for item in INPUTS], "settlements.json"):
        _real(canonical_dir / name)
    lo, hi = _window(start, end)
    held = _frames(canonical_dir) if frames is None else frames
    required = exposure_symbols(held, start=lo, end=hi)
    tickers = sorted({life_ticker(symbol) for symbol in required})
    acquired = tickers if symbols is None else sorted(set(symbols))
    for symbol in acquired:
        ArchiveKey(KIND, symbol, "2000-01-01")  # Enforce raw archive ticker syntax.
    if not set(tickers) <= set(acquired):
        raise OIScopeError("OI acquired scope omits a canonical exposed symbol; replan acquisition")
    keys = _catalog_keys(catalog, acquired, lo, hi)
    bars = held["bars_1h"]
    grid = set(bars.loc[(bars["open_time"] >= lo) & (bars["open_time"] < hi), "symbol"])
    plan = dict(
        schema=PLAN_SCHEMA,
        start=lo.isoformat(),
        end=hi.isoformat(),
        inputs={name: sha256_file(canonical_dir / (name + ".parquet")) for name in INPUTS},
        required_symbols=required,
        required_tickers=tickers,
        acquired_tickers=acquired,
        covered_symbols=sorted(str(name) for name in grid if life_ticker(str(name)) in acquired),
        catalog=dict(path=str(catalog.resolve()), sha256=sha256_file(catalog)),
        required_keys=len(keys),
        required_keys_sha256=digest([str(key) for key in keys]),
        policy=policy_sha256(),
        settlements_sha256=(
            sha256_file(canonical_dir / "settlements.json")
            if (canonical_dir / "settlements.json").exists()
            else None
        ),
    )
    return plan, keys


def acquisition_identity(store, keys):
    """Reverify the actual independently copied bytes, including the previous day's archive."""
    hashed = hashlib.sha256()
    for key in keys:
        record = store.record(key)
        if store.status(key) != "ok" or not isinstance(record, dict):
            raise OIScopeError(f"listed OI archive is not verified/stored: {key}")
        payload = _read_adoption_input(store.path(key), 64 * 1024 * 1024)
        sidecar = _read_adoption_input(store.checksum_path(key), 65536)
        actual = hashlib.sha256(payload).hexdigest()
        if (
            actual != record.get("sha256")
            or len(payload) != record.get("bytes")
            or actual != _parse_checksum(sidecar.decode("utf-8"), key.filename)
        ):
            raise OIScopeError("stored OI payload/sidecar differs from its verified V9 index")
        hashed.update(canonical([str(key), actual, len(payload)]) + b"\n")
    index = store.index_path(KIND)
    return dict(
        records_sha256=hashed.hexdigest(),
        count=len(keys),
        index_sha256=sha256_file(index) if index.exists() else hashlib.sha256(b"").hexdigest(),
    )


class _HashSink(io.RawIOBase):
    def __init__(self):
        self.hash = hashlib.sha256()
        self.position = 0

    def writable(self):
        return True

    def tell(self):
        return self.position

    def write(self, data):
        self.hash.update(data)
        self.position += len(data)
        return len(data)


def oi_semantics_sha256(frame):
    """Exact canonical value bytes; only the legitimate life-name relabeling is normalized."""
    schema = pa.schema(
        [
            ("hour", pa.timestamp("us", tz="UTC")),
            ("symbol", pa.string()),
            ("oi", pa.float64()),
            ("oi_value", pa.float64()),
            ("n_obs", pa.int64()),
            ("available_time", pa.timestamp("us", tz="UTC")),
        ]
    )
    normalized = frame.copy()
    normalized["symbol"] = normalized["symbol"].map(lambda value: life_ticker(str(value)))
    normalized = normalized.sort_values(["symbol", "hour"], kind="stable", ignore_index=True)
    table = pa.Table.from_pandas(normalized, schema=schema, preserve_index=False)
    table = table.replace_schema_metadata(None).combine_chunks()
    sink = _HashSink()
    with pa.PythonFile(sink, mode="w") as output, pa.ipc.new_stream(output, schema) as writer:
        for batch in table.to_batches(max_chunksize=65536):
            writer.write_batch(batch)
    return sink.hash.hexdigest()


def _validate_life_assignment(canonical_dir, frame):
    path = Path(canonical_dir) / "settlements.json"
    settlements = read_settlements(path) if path.exists() else {}
    plain = frame.copy()
    plain["symbol"] = plain["symbol"].map(lambda name: life_ticker(str(name))).astype("str")
    plain = plain.sort_values(["symbol", "hour"], kind="stable", ignore_index=True)
    expected = split_lives({"open_interest_1h": plain}, settlements).frames["open_interest_1h"]
    if not frame.reset_index(drop=True).equals(expected.reset_index(drop=True)):
        raise OIScopeError("canonical OI life assignment differs from the bound settlement mapping")


def _symbols_file(path):
    text = Path(path).read_text()
    try:
        payload = json.loads(text)
    except ValueError:
        values = [line.split("#", 1)[0].strip() for line in text.splitlines()]
        values = [value for value in values if value]
    else:
        values = payload.get("symbols") if isinstance(payload, dict) else payload
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise OIScopeError("OI acquired symbols file is malformed")
    return sorted(set(values))


def write_coverage(canonical_dir, plan, acquisition, store, frame, *, symbols_file):
    root = Path(canonical_dir)
    # Recheck inputs, catalog and actual raw index after the completed assembly.
    current, keys = plan_scope(
        root,
        plan["catalog"]["path"],
        start=plan["start"],
        end=plan["end"],
        symbols=plan["acquired_tickers"],
    )
    if (
        current != plan
        or acquisition_identity(store, keys) != acquisition
        or _symbols_file(symbols_file) != plan["acquired_tickers"]
    ):
        raise OIScopeError("OI inputs or acquisition changed during assembly")
    receipt = dict(
        schema=RECEIPT_SCHEMA,
        complete=True,
        plan=plan,
        raw_root=str(store.root.resolve()),
        acquisition=acquisition,
        symbols_file=dict(path=str(Path(symbols_file).resolve()), sha256=sha256_file(symbols_file)),
        output_sha256=sha256_file(root / "open_interest_1h.parquet"),
        output_semantics_sha256=oi_semantics_sha256(frame),
    )
    receipt["identity"] = digest(receipt)
    atomic_json(root / RECEIPT_NAME, receipt)
    return receipt


def validate_canonical(canonical_dir, frames, *, start, end):
    from .acquire.archives import ArchiveStore

    path = Path(canonical_dir) / RECEIPT_NAME
    if not path.exists():
        # Synthetic component fixtures remain usable; production provenance refuses this.
        return None
    receipt = json.loads(path.read_bytes())
    if (
        not isinstance(receipt, dict)
        or receipt.get("schema") != RECEIPT_SCHEMA
        or receipt.get("complete") is not True
        or receipt.get("identity") != digest({k: v for k, v in receipt.items() if k != "identity"})
    ):
        raise OIScopeError("invalid OI scope receipt")
    prior = receipt["plan"]
    symbols_source = receipt["symbols_file"]
    if (
        sha256_file(symbols_source["path"]) != symbols_source["sha256"]
        or _symbols_file(symbols_source["path"]) != prior["acquired_tickers"]
    ):
        raise OIScopeError("OI acquired symbols file changed after coverage was recorded")
    plan, keys = plan_scope(
        canonical_dir,
        prior["catalog"]["path"],
        start=start,
        end=end,
        symbols=prior["acquired_tickers"],
        frames=frames,
    )
    if plan != prior:
        raise OIScopeError("OI scope receipt is stale for the final canonical inputs; replan")
    if (
        acquisition_identity(ArchiveStore(Path(receipt["raw_root"])), keys)
        != receipt["acquisition"]
    ):
        raise OIScopeError("OI acquisition changed after its completed coverage receipt")
    _validate_life_assignment(canonical_dir, frames["open_interest_1h"])
    if oi_semantics_sha256(frames["open_interest_1h"]) != receipt["output_semantics_sha256"]:
        raise OIScopeError("canonical OI values changed after coverage was recorded")
    return dict(
        schema=METADATA_SCHEMA,
        receipt_sha256=sha256_file(path),
        receipt_identity=receipt["identity"],
        start=plan["start"],
        end=plan["end"],
        covered_symbols=plan["covered_symbols"],
        required_symbols=plan["required_symbols"],
        acquired_tickers=plan["acquired_tickers"],
        catalog_sha256=plan["catalog"]["sha256"],
        records_sha256=receipt["acquisition"]["records_sha256"],
        symbols_sha256=symbols_source["sha256"],
        final_output_sha256=sha256_file(Path(canonical_dir) / "open_interest_1h.parquet"),
    )


def metadata_problems(metadata, *, start=None, end=None):
    if not isinstance(metadata, dict) or metadata.get("schema") != METADATA_SCHEMA:
        return ["production generation lacks verified full-history OI exposure coverage"]
    try:
        for key in (
            "receipt_sha256",
            "receipt_identity",
            "catalog_sha256",
            "records_sha256",
            "final_output_sha256",
            "symbols_sha256",
        ):
            if not isinstance(metadata[key], str) or not _SHA.fullmatch(metadata[key]):
                raise ValueError(key)
        lo, hi = _window(metadata["start"], metadata["end"])
        for key in ("covered_symbols", "required_symbols", "acquired_tickers"):
            values = metadata[key]
            if not isinstance(values, list) or values != sorted(set(values)):
                raise ValueError(key)
            if not all(isinstance(value, str) and value for value in values):
                raise ValueError(key)
        if not set(metadata["required_symbols"]) <= set(metadata["covered_symbols"]):
            raise ValueError("required scope")
        if start is not None and lo > utc(start) or end is not None and hi < utc(end):
            raise ValueError("coverage window")
    except (KeyError, ValueError, TypeError):
        return ["production OI coverage metadata is malformed or omits required history"]
    return []


def assert_exposure_covered(metadata, symbols, membership, notices):
    problems = metadata_problems(metadata)
    reachable = set(membership["symbol"]) | set(notices["symbol"]) | set(BENCHMARKS.values())
    needed = reachable & set(symbols)
    if problems or not needed <= set(metadata["covered_symbols"]):
        raise OIScopeError(
            "new exposure requires verified full-history OI backfill before a decision"
        )


def mount_metadata(metadata, symbols, *, end):
    """Keep proof digests while hiding every sealed future member/notice name from a mount."""
    visible = set(symbols)
    out = dict(metadata)
    out["covered_symbols"] = sorted(visible & set(metadata["covered_symbols"]))
    out["required_symbols"] = sorted(visible & set(metadata["required_symbols"]))
    tickers = {life_ticker(symbol) for symbol in visible}
    out["acquired_tickers"] = sorted(tickers & set(metadata["acquired_tickers"]))
    out["end"] = utc(end).isoformat()
    return out
