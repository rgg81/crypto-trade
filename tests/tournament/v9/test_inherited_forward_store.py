"""Task 35: the forward store (ruling R-FORWARD-STORE): ``store.CausalStore.open`` on a forward
store, its append-log verification, and ``desk/forward_store.py``'s writer (seed, commit, crash
recovery, relayout, content-addressed tables).
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.fixtures.top40v9 import live_market as lm

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.datasets import DatasetError
from crypto_trade.tournament.v9.desk import forward_store, live_append
from crypto_trade.tournament.v9.desk.forward_store import (
    ForwardStoreError,
    ForwardWriter,
    StoreBusyError,
    check_segment,
)
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v9.store import (
    APPEND_LOG,
    BAR_ARRAYS,
    MANIFEST,
    CausalStore,
    GenerationError,
    open_forward,
)

NOW = lm.BASE_END + pd.Timedelta(hours=1, minutes=5)
HOUR = pd.Timedelta(hours=1)


@pytest.fixture
def market() -> lm.Market:
    return lm.Market(now=NOW)


@pytest.fixture
def gen(tmp_path: Path) -> Path:
    return lm.generation(tmp_path)


def append(gen: Path, fwd: Path, market: lm.Market, now: pd.Timestamp | None = None, **kwargs):
    if now is not None:
        market.now = now
    with market.proxy_client() as proxy:
        return live_append.append_live(
            gen, fwd, proxy=proxy, now=market.now, clock=lambda: market.now, **kwargs
        )


def poke(fwd: Path, name: str, at: pd.Timestamp, symbol: str, value) -> None:
    """Write one cell of a forward array in place, as a corrupting process would."""

    manifest = json.loads((fwd / MANIFEST).read_bytes())
    column = manifest["symbols"].index(symbol)
    row = int((at - pd.Timestamp(manifest["start"])) // HOUR)
    array = np.load(fwd / manifest["layout"] / f"{name}.npy", mmap_mode="r+")
    array[row, column] = value
    array.flush()
    del array


# --------------------------------------------------------------------------------------------------
# opening and verifying


def test_a_forward_store_opens_through_causal_store(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    for mode in ("appendlog", True, False):
        store = CausalStore.open(fwd, kind="forward", verify=mode)
        assert store.kind == "forward" and store.cut is None
    assert CausalStore.open(fwd, verify="appendlog").kind == "forward"
    # M1: a forward store opens only when asked for; where a frozen one is expected, refused
    for mode in (True, False):
        with pytest.raises(GenerationError, match="manifest keys"):
            CausalStore.open(fwd, verify=mode)
    # a frozen generation still opens as before; appendlog verification is for forward stores
    assert CausalStore.open(gen).kind == "generation"
    assert CausalStore.open(gen, kind="generation").kind == "generation"
    with pytest.raises(GenerationError):
        CausalStore.open(gen, kind="mount")
    with pytest.raises(GenerationError):
        CausalStore.open(gen, verify="appendlog")
    with pytest.raises(ValueError):
        CausalStore.open(fwd, verify="rehash")
    with pytest.raises(ValueError):
        CausalStore.open(fwd, kind="frozen")
    forward_id = CausalStore.open(fwd, kind="forward", verify=False).id
    CausalStore.open(fwd, kind="forward", expected_id=forward_id)
    with pytest.raises(GenerationError):
        CausalStore.open(fwd, kind="forward", expected_id="0" * 64)


def test_a_changed_appended_row_fails_verification(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    poke(fwd, "bars/close", lm.BASE_END, "AAAUSDT", 1.0)
    with pytest.raises(GenerationError, match="bar row .* changed"):
        CausalStore.open(fwd, verify="appendlog")
    CausalStore.open(fwd, kind="forward", verify=False)  # presence only
    with pytest.raises(live_append.RefusalError):
        append(gen, fwd, market, now=NOW + HOUR)


def test_a_changed_oi_row_fails_verification(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    poke(fwd, "oi/oi", lm.BASE_END - HOUR, "BBBUSDT", np.nan)
    with pytest.raises(GenerationError, match="OI row .* changed"):
        CausalStore.open(fwd, verify="appendlog")


def test_a_changed_seeded_row_fails_deep_verification_only(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    poke(fwd, "bars/open", lm.START + 10 * HOUR, "CCCUSDT", 1.0)
    CausalStore.open(fwd, verify="appendlog")
    with pytest.raises(GenerationError, match="seeded bar rows changed"):
        CausalStore.open(fwd, kind="forward", verify=True)


def test_a_cell_of_a_later_column_in_an_earlier_row_fails_verification(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    report = append(gen, fwd, market, now=lm.NEW_ONBOARD + pd.Timedelta(hours=2, minutes=5))
    assert report.symbols_added == (lm.NEW_LISTING,)
    CausalStore.open(fwd, verify="appendlog")
    poke(fwd, "bars/open", lm.BASE_END - 5 * HOUR, lm.NEW_LISTING, 1.0)  # a seeded row
    with pytest.raises(GenerationError, match="column added after"):
        CausalStore.open(fwd, verify="appendlog")


def test_a_changed_table_or_log_or_manifest_fails_verification(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    pristine = {
        path: path.read_bytes() for path in fwd.rglob("*") if path.is_file() and path.suffix
    }
    manifest = json.loads((fwd / MANIFEST).read_bytes())

    table = fwd / manifest["tables"]["funding"]["file"]
    table.chmod(0o644)
    data = bytearray(table.read_bytes())
    data[len(data) // 2] ^= 0xFF
    table.write_bytes(bytes(data))
    with pytest.raises(GenerationError, match="funding"):
        CausalStore.open(fwd, verify="appendlog")
    table.write_bytes(pristine[table])

    log = fwd / APPEND_LOG
    lines = log.read_bytes().splitlines(keepends=True)
    entry = json.loads(lines[-1])
    entry["bars"][0] = "0" * 64
    entry["hash"] = hashchain.entry_hash(entry)  # a consistent re-hash: the head no longer matches
    log.write_bytes(b"".join([*lines[:-1], hashchain.canonical(entry) + b"\n"]))
    with pytest.raises(GenerationError, match="head"):
        CausalStore.open(fwd, verify="appendlog")
    log.write_bytes(pristine[log])

    body = json.loads((fwd / MANIFEST).read_bytes())
    body["shape"][0] += 1  # claims a row the log never committed
    body["end"] = (pd.Timestamp(body["end"]) + HOUR).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    (fwd / MANIFEST).write_bytes(hashchain.canonical(body))
    with pytest.raises(GenerationError, match="rows"):
        CausalStore.open(fwd, verify="appendlog")
    (fwd / MANIFEST).write_bytes(pristine[fwd / MANIFEST])
    CausalStore.open(fwd, kind="forward", verify=True)


# --------------------------------------------------------------------------------------------------
# the writer


def test_a_writer_that_dies_before_its_manifest_leaves_nothing_visible(
    tmp_path: Path, gen: Path, market: lm.Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    fwd, twin = tmp_path / "forward", tmp_path / "twin"
    append(gen, fwd, market)
    append(gen, twin, market)
    committed = (fwd / MANIFEST).read_bytes()
    real = forward_store._write_atomic

    def die(path: Path, data: bytes) -> None:
        if path.name == MANIFEST:
            raise OSError("killed before the manifest")
        real(path, data)

    monkeypatch.setattr(forward_store, "_write_atomic", die)
    with pytest.raises(live_append.RefusalError, match="OSError: killed before the manifest"):
        append(gen, fwd, market, now=NOW + HOUR)
    monkeypatch.setattr(forward_store, "_write_atomic", real)
    assert (fwd / MANIFEST).read_bytes() == committed
    assert len(hashchain.read_chain(fwd / APPEND_LOG)) == 3  # one uncommitted entry
    CausalStore.open(fwd, verify="appendlog")  # readers verify the committed prefix only

    report = append(gen, fwd, market, now=NOW + HOUR)
    assert any("uncommitted append-log tail" in item for item in report.recovered)
    assert any(item.startswith("segment ") for item in report.recovered)
    append(gen, twin, market, now=NOW + HOUR)
    left, right = (
        CausalStore.open(fwd, kind="forward", verify=True),
        CausalStore.open(twin, kind="forward", verify=True),
    )
    for name in ("bars/close", "oi/oi"):
        assert np.array_equal(
            np.asarray(left.raw_array(name)), np.asarray(right.raw_array(name)), equal_nan=True
        )


def test_the_arrays_move_to_a_larger_layout_when_full(
    tmp_path: Path, gen: Path, market: lm.Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(forward_store, "SPARE_HOURS", 2)
    monkeypatch.setattr(forward_store, "SPARE_SYMBOLS", 0)
    fwd = tmp_path / "forward"
    report = append(gen, fwd, market, now=lm.NEW_ONBOARD + pd.Timedelta(hours=2, minutes=5))
    manifest = json.loads((fwd / MANIFEST).read_bytes())
    assert manifest["layout"] == "arrays/L0001"
    assert manifest["shape"][1] == len(lm.SYMBOLS) + 1 == manifest["capacity"][1] - 0
    assert report.symbols_added == (lm.NEW_LISTING,)
    CausalStore.open(fwd, kind="forward", verify=True)
    assert (fwd / "arrays" / "L0000").exists()  # kept for a reader of the previous manifest
    append(gen, fwd, market, now=market.now + HOUR)  # relayout again (2 spare hours were used)
    append(gen, fwd, market, now=market.now + 5 * HOUR)
    assert not (fwd / "arrays" / "L0000").exists()
    CausalStore.open(fwd, kind="forward", verify=True)


def test_a_reader_of_the_previous_manifest_keeps_its_tables(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    before = CausalStore.open(fwd, verify="appendlog").raw_table("funding")
    reader = CausalStore.open(fwd, verify="appendlog")  # opened; its tables are read lazily
    # the 08:00 settlements join with the 08:00 bar, closed at 09:00
    append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=9, minutes=5))
    assert reader.raw_table("funding").equals(before)  # the version its manifest names
    assert len(CausalStore.open(fwd, verify="appendlog").raw_table("funding")) > len(before)


def test_one_writer_at_a_time(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    with forward_store.locked(fwd):
        with pytest.raises(StoreBusyError):
            with forward_store.locked(fwd):
                pass
        with pytest.raises(live_append.TransientError):
            append(gen, fwd, market)


def test_seed_refuses_an_occupied_root_and_a_mount(tmp_path: Path, gen: Path) -> None:
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "something").write_text("x")
    with pytest.raises(ForwardStoreError):
        forward_store.seed(gen, occupied, now=NOW)
    mount_id = build_is_mount(gen, tmp_path / "mounts", cut=lm.BASE_END - pd.Timedelta(weeks=4))
    with pytest.raises(ForwardStoreError, match="mount"):
        forward_store.seed(tmp_path / "mounts" / f"is-{mount_id}", tmp_path / "f2", now=NOW)


def test_the_writer_never_writes_a_committed_row(tmp_path: Path, gen: Path) -> None:
    fwd = tmp_path / "forward"
    forward_store.seed(gen, fwd, now=NOW)
    writer = ForwardWriter(fwd)
    writer.prepare(rows=writer.rows + 1, oi_rows=writer.oi_rows, symbols=[])
    with pytest.raises(ForwardStoreError, match="never rewritten"):
        writer.stage_rows(
            BAR_ARRAYS,
            0,
            np.array([writer.rows - 1]),
            {name: 1.0 for name in BAR_ARRAYS},
        )
    with pytest.raises(ForwardStoreError, match="only extend"):
        writer.prepare(rows=writer.rows - 1, oi_rows=writer.oi_rows, symbols=[])


def test_segments_carry_their_available_time(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    rows = forward_store.read_segments(fwd, "bars_1h")
    check_segment("bars_1h", rows)
    early = rows.copy()
    early["available_time"] = early["open_time"]  # before the bar closed
    with pytest.raises(DatasetError, match="available before"):
        check_segment("bars_1h", early)
    path = next((fwd / forward_store.SEGMENT_DIR).iterdir())
    assert oct(path.stat().st_mode & 0o777) == "0o555"
    assert all(oct(f.stat().st_mode & 0o777) == "0o444" for f in path.iterdir())
    assert open_forward(fwd, verify="appendlog").manifest["appendlog"]["entries"] == 2


# --------------------------------------------------------------------------------------------------
# fix round 1: the tables' append-only proof (I7), the dead writer's cells (M2), durability (M3),
# checkpointed segment hashing (M7)


def _altering(monkeypatch: pytest.MonkeyPatch, name: str, alter) -> None:
    """Make the writer alter a committed row of table ``name`` whenever it replaces that table."""

    real = forward_store.ForwardWriter.replace_table

    def replace_table(self, table, frame):
        if table == name:
            frame = alter(frame.copy())
        return real(self, table, frame)

    monkeypatch.setattr(forward_store.ForwardWriter, "replace_table", replace_table)


def test_a_writer_that_alters_a_committed_funding_row_is_caught(
    tmp_path: Path, gen: Path, market: lm.Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)

    def alter(frame):
        frame.loc[0, "rate"] = frame.loc[0, "rate"] + 1e-6  # the oldest, frozen row
        return frame

    _altering(monkeypatch, "funding", alter)
    append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=9, minutes=5))
    with pytest.raises(GenerationError, match="a committed row of funding changed"):
        CausalStore.open(fwd, verify="appendlog")


def test_a_writer_that_drops_a_committed_membership_row_is_caught(
    tmp_path: Path, gen: Path, market: lm.Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)

    def alter(frame):
        return frame.iloc[1:].reset_index(drop=True)  # the oldest week loses a row

    _altering(monkeypatch, "membership", alter)
    append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=2, minutes=5))
    with pytest.raises(GenerationError, match="membership"):
        CausalStore.open(fwd, verify="appendlog")


def test_a_writer_whose_table_disagrees_with_its_segment_is_caught(
    tmp_path: Path, gen: Path, market: lm.Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows an append adds to a table must be its segment's rows, unchanged."""

    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    new = lm.BASE_END + pd.Timedelta(hours=8)

    def alter(frame):
        added = frame["funding_time"] >= new  # this append's rows, not in its segment so
        frame.loc[added, "rate"] = frame.loc[added, "rate"] + 1e-6
        return frame

    _altering(monkeypatch, "funding", alter)
    append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=9, minutes=5))
    with pytest.raises(GenerationError, match="the rows it added to funding are not in the table"):
        CausalStore.open(fwd, verify="appendlog")


def test_a_writer_that_rewrites_an_unchanged_tables_proof_is_caught(
    tmp_path: Path, gen: Path, market: lm.Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    real = forward_store._proofs

    def lying(tables):  # a proof for a table this append never replaced
        return {**real(tables), "notices_available": {"rows": 1, "digest": "f" * 64}}

    monkeypatch.setattr(forward_store, "_proofs", lying)
    append(gen, fwd, market, now=NOW + HOUR)
    with pytest.raises(GenerationError, match="notices_available: its proof changed"):
        CausalStore.open(fwd, verify="appendlog")


def test_deep_verification_finds_a_broken_step_behind_the_last(
    tmp_path: Path, gen: Path, market: lm.Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer alters a committed funding row; a later writer that skips the open's check appends
    on top of it. Every reader checks the last step (sound); the deep walk finds the broken one."""

    fwd = tmp_path / "forward"
    append(gen, fwd, market)

    def alter(frame):
        frame.loc[0, "rate"] = frame.loc[0, "rate"] + 1e-6  # the oldest, frozen row
        return frame

    with monkeypatch.context() as patch:
        _altering(patch, "funding", alter)
        append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=9, minutes=5))
    with pytest.raises(GenerationError, match="a committed row of funding changed"):
        CausalStore.open(fwd, verify="appendlog")
    real = forward_store.open_forward
    with monkeypatch.context() as patch:
        patch.setattr(
            forward_store, "open_forward", lambda root, **kwargs: real(root, verify=False)
        )
        report = append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=17, minutes=5))
    assert report.appended["funding"] > 0  # the 16:00 events: funding changed again
    CausalStore.open(fwd, verify="appendlog")
    with pytest.raises(GenerationError, match="entry 2: a committed row of funding changed"):
        CausalStore.open(fwd, kind="forward", verify=True)


def test_deep_verification_walks_every_table_back_to_the_seed(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    for hours in (1, 2, 9, 17):
        append(gen, fwd, market, now=lm.BASE_END + pd.Timedelta(hours=hours, minutes=5))
    CausalStore.open(fwd, kind="forward", verify=True)
    # an older segment's funding rows edited: the last step still checks, the walk does not
    chain = hashchain.read_chain(fwd / APPEND_LOG)
    older = next(
        e for e in chain[1:-1] if e["segment"] and "funding.parquet" in e["segment"]["files"]
    )
    path = fwd / older["segment"]["path"] / "funding.parquet"
    path.parent.chmod(0o755)
    path.chmod(0o644)
    rows = pd.read_parquet(path)
    rows.loc[0, "rate"] += 1.0
    rows.to_parquet(path, index=False)
    CausalStore.open(fwd, verify="appendlog")  # checkpointed: not re-hashed by every reader
    with pytest.raises(GenerationError, match="segment file funding.parquet"):
        CausalStore.open(fwd, kind="forward", verify=True)


def test_the_last_segment_is_always_rehashed(tmp_path: Path, gen: Path, market: lm.Market) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    append(gen, fwd, market, now=NOW + HOUR)
    last = hashchain.read_chain(fwd / APPEND_LOG)[-1]
    path = fwd / last["segment"]["path"] / "meta.json"
    path.parent.chmod(0o755)
    path.chmod(0o644)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(GenerationError, match="segment file meta.json"):
        CausalStore.open(fwd, verify="appendlog")


def test_prepare_clears_a_dead_writers_cells_the_retry_does_not_restage(
    tmp_path: Path, gen: Path, market: lm.Market
) -> None:
    fwd = tmp_path / "forward"
    append(gen, fwd, market)
    with forward_store.locked(fwd):
        dead = ForwardWriter(fwd)
        dead.prepare(rows=dead.rows + 1, oi_rows=dead.oi_rows + 1, symbols=[])
        column = dead.column("EEEUSDT")
        dead.stage_rows(BAR_ARRAYS, column, np.array([dead.rows]), {n: 7.0 for n in BAR_ARRAYS})
        dead.stage_rows(
            forward_store.OI_ARRAYS,
            column,
            np.array([dead.oi_rows]),
            {"oi/oi": 7.0, "oi/oi_value": 7.0},
        )
        for array in dead.arrays.values():
            array.flush()
        del dead  # dies before committing
    market.delisted = {"EEEUSDT"}  # the retry does not fetch it
    append(gen, fwd, market, now=NOW + HOUR)
    store = CausalStore.open(fwd, verify="appendlog")
    col, at = column_of(store, "EEEUSDT"), row_of(store, lm.BASE_END + HOUR)
    assert np.isnan(store.raw_array("bars/close")[at, col])
    assert not store.raw_array("traded")[at, col]
    assert np.isnan(store.raw_array("oi/oi")[row_of(store, lm.BASE_END), col])


def test_a_killed_seed_leaves_nothing_behind(tmp_path: Path, gen: Path) -> None:
    junk = tmp_path / ".seeding-forward-dead1234"
    (junk / "arrays").mkdir(parents=True)
    (junk / "arrays" / "huge.npy").write_bytes(b"x" * 1024)
    forward_store.seed(gen, tmp_path / "forward", now=NOW)
    assert not junk.exists()


def column_of(store: CausalStore, symbol: str) -> int:
    return list(store.symbols).index(symbol)


def row_of(store: CausalStore, at: pd.Timestamp) -> int:
    return int((at - store.start) // HOUR)
