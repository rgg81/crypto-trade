"""Accessor-level acceptance: a good fixture passes, and each V16 defect is rejected.

The adversarial cases reconstruct a *hash-valid* store — the manifest is rebuilt after the corruption,
exactly as the appender does — so the rejection comes from the semantic invariant, not from a hash or
shape mismatch. This is the point: a mis-ordered funding table or a wrong-rule universe passes every
manifest check and serves nothing / changes who is tradable. A suite that only passes on a good store
proves nothing; these cases prove the suite cannot quietly accept the defects that cost V16 its numbers.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import acceptance as acc
from crypto_trade.tournament.v9.policy import UniverseRule
from crypto_trade.tournament.v9.store import CausalStore, GenerationError
from crypto_trade.tournament.v9.synthetic import make_fixture_store


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _writable(gen: Path, dest: Path) -> Path:
    shutil.copytree(gen, dest)
    dest.chmod(0o755)
    for path in dest.rglob("*"):
        path.chmod(0o644 if path.is_file() else 0o755)
    return dest


def _reseal(directory: Path) -> str:
    """Rebuild the manifest from the files actually present (the appender's path) and return its id.

    After this the store passes hash and inventory verification, so any rejection downstream is a
    semantic acceptance failure, not a structural one.
    """

    manifest = json.loads((directory / "manifest.json").read_text())
    files = {}
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.name == "manifest.json":
            continue
        entry = {"bytes": path.stat().st_size, "sha256": _sha256(path)}
        if path.suffix == ".npy":
            array = np.load(path, mmap_mode="r")
            entry["dtype"] = str(array.dtype)
            entry["shape"] = list(array.shape)
        files[str(path.relative_to(directory))] = entry
    manifest["files"] = files
    hours = np.load(directory / "hours.npy")
    symbols = json.loads((directory / "symbols.json").read_text())
    manifest["shape"] = [len(hours), len(symbols)]
    body = json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    identity = hashlib.sha256(body).hexdigest()
    (directory / "manifest.json").write_bytes(body)
    return identity


def _corrupt(gen: Path, tmp_path: Path, mutate) -> Path:
    work = _writable(gen, tmp_path / "work")
    mutate(work)
    identity = _reseal(work)
    final = tmp_path / identity
    work.rename(final)
    return final


def _must_reject(child: Path, invariant: str, *, parent: Path | None = None) -> None:
    with pytest.raises((acc.AcceptanceError, GenerationError)) as exc:
        acc.accept_generation(child, parent=parent)
    if isinstance(exc.value, acc.AcceptanceError):
        assert exc.value.invariant == invariant, f"expected {invariant}, got {exc.value.invariant}"


def _rule_consistent(gen: Path, dest_root: Path) -> Path:
    """A generation whose stored membership IS the edition rule on its own bars.

    The shared fixture assigns members by a synthetic shortcut (full universe from week one), so it
    does not satisfy the seasoned ``UniverseRule``. Acceptance is an invariant of *real* generations,
    which are built by ``build_membership``; rebuild the fixture's membership with the real rule and
    reseal so the test exercises that invariant rather than the fixture's shortcut.
    """

    work = _writable(gen, dest_root / "work")
    end = pd.Timestamp(json.loads((work / "manifest.json").read_text())["end"])
    rebuilt = acc.rebuild_membership(work, UniverseRule(), end=end)
    columns = [c for c in ("week", "symbol", "rank", "median_quote_volume") if c in rebuilt.columns]
    rebuilt = rebuilt[columns]
    rebuilt["week"] = rebuilt["week"].astype("datetime64[us, UTC]")
    rebuilt.to_parquet(work / "membership.parquet", index=False)
    identity = _reseal(work)
    final = dest_root / identity
    work.rename(final)
    return final


@pytest.fixture(scope="module")
def good(tmp_path_factory) -> Path:
    raw = make_fixture_store(
        tmp_path_factory.mktemp("acceptance-raw"), n_symbols=45, weeks=60, start="2021-01-04", seed=0
    )
    return _rule_consistent(raw, tmp_path_factory.mktemp("acceptance-good"))


def test_good_fixture_accepted(good):
    report = acc.accept_generation(good)
    assert report["shape"] == [10080, 45]
    assert len(report["serving"]) == 3
    assert all(p["members"] > 0 and p["funding_rows"] > 0 for p in report["serving"])


def test_good_fixture_accepted_with_parent(good, tmp_path):
    parent = _writable(good, tmp_path / "parent")
    identity = _reseal(parent)
    parent = parent.rename(tmp_path / identity)
    report = acc.accept_generation(good, parent=parent)
    assert report["parent"] is not None


def test_reject_time_major_funding(good, tmp_path):
    def mutate(work):
        funding = pd.read_parquet(work / "funding.parquet")
        funding = funding.sort_values(["funding_time", "symbol"], kind="stable").reset_index(drop=True)
        funding.to_parquet(work / "funding.parquet", index=False)

    child = _corrupt(good, tmp_path, mutate)
    # opens cleanly (hash valid) but the per-symbol spans collapse: the lookup is the test
    CausalStore.open(child, verify=True, kind="generation")
    _must_reject(child, "funding_order")


def test_reject_seam_duplicate(good, tmp_path):
    def mutate(work):
        funding = pd.read_parquet(work / "funding.parquet")
        row = funding.iloc[[0]].copy()
        funding = pd.concat([funding, row], ignore_index=True)
        funding = funding.sort_values(["symbol", "funding_time"], kind="stable").reset_index(drop=True)
        funding.to_parquet(work / "funding.parquet", index=False)

    child = _corrupt(good, tmp_path, mutate)
    _must_reject(child, "funding_order")


def test_reject_unextended_derived_array(good, tmp_path):
    def mutate(work):
        traded = np.load(work / "traded.npy")
        np.save(work / "traded.npy", traded[:-8])  # hours axis extended, derived panel left behind

    child = _corrupt(good, tmp_path, mutate)
    _must_reject(child, "derived_shapes")


def test_reject_wrong_rule_universe(good, tmp_path):
    def mutate(work):
        end = pd.Timestamp(json.loads((work / "manifest.json").read_text())["end"])
        wrong = acc.rebuild_membership(work, UniverseRule(size=20), end=end)
        columns = [c for c in ("week", "symbol", "rank", "median_quote_volume") if c in wrong.columns]
        wrong = wrong[columns]
        wrong["week"] = wrong["week"].astype("datetime64[us, UTC]")
        wrong.to_parquet(work / "membership.parquet", index=False)

    child = _corrupt(good, tmp_path, mutate)
    _must_reject(child, "membership_rule")


def test_reject_permuted_columns(good, tmp_path):
    def mutate(work):
        # permute CLOSE only: the universe (quote_volume) is untouched, so this isolates history_intact
        close = np.load(work / "bars/close.npy")
        close[:, [0, 1]] = close[:, [1, 0]]
        np.save(work / "bars/close.npy", close)

    child = _corrupt(good, tmp_path, mutate)
    parent = _writable(good, tmp_path / "parent")
    identity = _reseal(parent)
    parent = parent.rename(tmp_path / identity)
    _must_reject(child, "history_intact", parent=parent)


def test_reject_displaced_first_bar(good, tmp_path):
    def mutate(work):
        close = np.load(work / "bars/close.npy")
        shifted = np.full_like(close, np.nan)
        shifted[8:, 0] = close[:-8, 0]  # symbol 0's history displaced by 8 hours
        np.save(work / "bars/close.npy", shifted)

    child = _corrupt(good, tmp_path, mutate)
    parent = _writable(good, tmp_path / "parent")
    identity = _reseal(parent)
    parent = parent.rename(tmp_path / identity)
    _must_reject(child, "history_intact", parent=parent)


def test_reject_rewritten_funding_history(good, tmp_path):
    def mutate(work):
        funding = pd.read_parquet(work / "funding.parquet")
        funding.loc[funding.index[0], "rate"] = float(funding.iloc[0]["rate"]) + 0.01
        funding.to_parquet(work / "funding.parquet", index=False)

    child = _corrupt(good, tmp_path, mutate)
    parent = _writable(good, tmp_path / "parent")
    identity = _reseal(parent)
    parent = parent.rename(tmp_path / identity)
    _must_reject(child, "history_intact", parent=parent)


def test_reject_universe_drift_from_refetch(good, tmp_path):
    def mutate(work):
        # re-rank the universe by boosting one symbol's volume, then rebuild the stored membership with
        # the CORRECT rule on the corrupted bars: membership_rule passes, parent reproduction fails.
        quote = np.load(work / "bars/quote_volume.npy")
        quote[:, 0] = quote[:, 0] * 1000.0
        np.save(work / "bars/quote_volume.npy", quote)
        end = pd.Timestamp(json.loads((work / "manifest.json").read_text())["end"])
        rebuilt = acc.rebuild_membership(work, UniverseRule(), end=end)
        columns = [c for c in ("week", "symbol", "rank", "median_quote_volume") if c in rebuilt.columns]
        rebuilt = rebuilt[columns]
        rebuilt["week"] = rebuilt["week"].astype("datetime64[us, UTC]")
        rebuilt.to_parquet(work / "membership.parquet", index=False)

    child = _corrupt(good, tmp_path, mutate)
    parent = _writable(good, tmp_path / "parent")
    identity = _reseal(parent)
    parent = parent.rename(tmp_path / identity)
    _must_reject(child, "universe_reproduction", parent=parent)


_HOUR_US = 3_600_000_000


def _extend(gen: Path, dest_root: Path, extra_hours: int = 168, admit: str | None = None) -> Path:
    """Append empty hours (and optionally admit one empty-history symbol), preserving the prefix.

    The synthetic analogue of the appender's array extension: no fetch, the new rows are NaN/False, so
    the original prefix stays byte-identical and the lineage proof is what is under test.
    """

    work = _writable(gen, dest_root / "work")
    hours = np.load(work / "hours.npy")
    symbols = json.loads((work / "symbols.json").read_text())
    new_hours = np.arange(hours[-1] + _HOUR_US, hours[-1] + _HOUR_US * (extra_hours + 1), _HOUR_US, dtype=np.int64)
    columns = sorted(symbols + ([admit] if admit else []))
    width = len(columns)
    position = {s: i for i, s in enumerate(columns)}

    def widen(old, fill):
        if old.shape[1] == width and symbols == columns:
            return old
        out = np.full((old.shape[0], width), fill, dtype=old.dtype)
        for i, s in enumerate(symbols):
            out[:, position[s]] = old[:, i]
        return out

    for name in acc.BAR_ARRAYS:
        old = widen(np.load(work / "bars" / f"{name}.npy"), np.nan)
        np.save(work / "bars" / f"{name}.npy", np.concatenate([old, np.full((extra_hours, width), np.nan)]))
    np.save(work / "hours.npy", np.concatenate([hours, new_hours]))
    traded = widen(np.load(work / "traded.npy"), False)
    np.save(work / "traded.npy", np.concatenate([traded, np.zeros((extra_hours, width), dtype=bool)]))
    for name in ("oi.npy", "oi_value.npy"):
        path = work / "oi" / name
        if path.is_file():
            old = widen(np.load(path), np.nan)
            np.save(path, np.concatenate([old, np.full((extra_hours, width), np.nan)]))
    if admit:
        (work / "symbols.json").write_text(json.dumps(columns, indent=2) + "\n")
        contracts = pd.read_parquet(work / "contracts.parquet")
        row = {c: contracts.iloc[0][c] for c in contracts.columns}
        row.update(symbol=admit, base=admit.replace("USDT", ""), reasons="admitted_prospectively",
                   eligible=True, archive_only=False)
        stamp = pd.Timestamp(int(new_hours[0]), unit="us", tz="UTC")
        for c in ("onboard_time", "first_bar", "last_real_bar"):
            row[c] = stamp
        contracts = pd.concat([contracts, pd.DataFrame([row])], ignore_index=True)
        for c in ("onboard_time", "first_bar", "last_real_bar"):
            contracts[c] = pd.to_datetime(contracts[c], utc=True).astype("datetime64[us, UTC]")
        for c in ("symbol", "base", "reasons"):
            contracts[c] = contracts[c].astype("str")
        contracts = contracts.sort_values("symbol").reset_index(drop=True)
        contracts.to_parquet(work / "contracts.parquet", index=False)
    manifest = json.loads((work / "manifest.json").read_text())
    manifest["end"] = (pd.Timestamp(int(new_hours[-1]), unit="us", tz="UTC") + pd.Timedelta(hours=1)).isoformat()
    (work / "manifest.json").write_text(json.dumps(manifest))
    identity = _reseal(work)
    final = dest_root / identity
    work.rename(final)
    return final


def test_declare_extension_pure(good, tmp_path):
    child = _extend(good, tmp_path, extra_hours=168)
    record = acc.declare_extension(good, child)
    assert record["verified"] is True
    assert record["parent_id"] != record["child_id"]
    assert record["child_hours"] == record["parent_hours"] + 168
    assert record["prefix_hash"] == acc.prefix_hash(good, record["parent_hours"])


def test_declare_extension_with_admission(good, tmp_path):
    child = _extend(good, tmp_path, extra_hours=168, admit="ZZZNEWUSDT")
    record = acc.declare_extension(good, child)
    assert record["verified"] is True
    # the admitted column does not change the original symbols' prefix fingerprint
    assert record["prefix_hash"] == acc.prefix_hash(good, record["parent_hours"])


def test_declare_extension_rejects_rewritten_prefix(good, tmp_path):
    child = _extend(good, tmp_path, extra_hours=168)
    work = _writable(child, tmp_path / "rewrite")
    close = np.load(work / "bars/close.npy")
    close[0, 0] = close[0, 0] + 1.0  # rewrite a parent row
    np.save(work / "bars/close.npy", close)
    identity = _reseal(work)
    child = work.rename(tmp_path / identity)
    _must_reject(child, "history_intact", parent=good)
    with pytest.raises(acc.AcceptanceError):
        acc.declare_extension(good, child)


def test_declare_extension_rejects_no_new_hours(good, tmp_path):
    copy = _writable(good, tmp_path / "same")
    identity = _reseal(copy)
    copy = copy.rename(tmp_path / identity)
    with pytest.raises(acc.AcceptanceError) as exc:
        acc.declare_extension(good, copy)
    assert exc.value.invariant == "extension"


def test_prefix_hash_is_name_keyed(good):
    store = CausalStore.open(good, verify=True, kind="generation")
    symbols = list(store.symbols)
    n = len(store.hours)
    forward = acc.prefix_hash(good, n, symbols)
    reversed_ = acc.prefix_hash(good, n, list(reversed(symbols)))
    assert forward == reversed_  # column order does not matter
    subset = acc.prefix_hash(good, n, symbols[:10])
    assert subset != forward  # a different symbol set is a different prefix