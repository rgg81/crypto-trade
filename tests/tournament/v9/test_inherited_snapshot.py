"""Frozen generations, the IS mount and the sealed partition (spec §5 step 8, §10; plan Task 12).

The generation is the organizer's frozen record through ``end``; the IS mount is the same record
cut at a Monday, and is what teams see. Three properties carry the weight:

- **Nothing at or after the horizon.** A generation holds only rows final before ``end`` and a
  mount only rows final before ``cut`` -- every array row, every table row, every OI bucket by its
  available time, every exit price by the minute it filled.
- **The mount is the generation, cut.** For every request before the cut, a store over the mount
  answers exactly as a store over the generation. Otherwise a team's kit would disagree with the
  official run.
- **Content-addressed and tamper-evident.** The id is the sha256 of the canonical manifest, the
  directory is named after it, and every file is hashed; the same inputs give the same id.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pickle
import shutil
import stat
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow
import pytest
from tests.tournament.v9_fixtures import (
    CANONICAL_NAMES,
    fixture_facts,
    fixture_frames,
    make_fixture_mount,
    make_fixture_store,
    write_canonical,
)

from crypto_trade.tournament.v9 import freeze_record as freeze_record_module
from crypto_trade.tournament.v9.datasets import DatasetError, validate_frame
from crypto_trade.tournament.v9.freeze_record import FreezeRecord, write_freeze_record
from crypto_trade.tournament.v9.policy import POLICY, policy_sha256
from crypto_trade.tournament.v9.sdk import BAR_FIELDS, OI_FIELDS
from crypto_trade.tournament.v9.snapshot import (
    EXTRA_TABLES,
    MOUNT_PREFIX,
    TERMINATION_GAP_DAYS,
    GenerationError,
    SealedAccessError,
    build_generation,
    build_is_mount,
    build_sealed_partition,
    validate_table,
    verify_generation,
)
from crypto_trade.tournament.v9.store import CausalityError, CausalStore

SMALL = {"n_symbols": 10, "weeks": 8}
LIBRARIES = {"numpy": np.__version__, "pandas": pd.__version__, "pyarrow": pyarrow.__version__}
HOUR = pd.Timedelta(hours=1)
WEEK = pd.Timedelta(weeks=1)
LAG = pd.Timedelta(minutes=POLICY.lifecycle.oi_available_lag_minutes)
TABLES = (
    "funding",
    "membership",
    "notices",
    "contracts",
    "klines_1m_events",
    "exits",
    "terminations",
)
TIME_COLUMN = {
    "funding": "funding_time",
    "membership": "week",
    "notices": "announced_at",
    "klines_1m_events": "open_time",
    "exits": "exit_time",
    "terminations": "last_real_bar",
}


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def _expected_files(*, mount: bool) -> set[str]:
    names = {"manifest.json", "hours.npy", "symbols.json", "traded.npy"}
    names |= {f"bars/{field}.npy" for field in BAR_FIELDS}
    names |= {f"oi/{field}.npy" for field in OI_FIELDS}
    names |= {f"{table}.parquet" for table in TABLES if not (mount and table == "contracts")}
    return names


def _build(tmp_path: Path, frames: dict[str, pd.DataFrame], **kwargs) -> Path:
    canonical = write_canonical(tmp_path / "canonical", frames)
    facts = fixture_facts(**SMALL)
    kwargs.setdefault("end", facts.end)
    kwargs.setdefault("start", facts.start)
    generation_id = build_generation(canonical, tmp_path / "gen", **kwargs)
    return tmp_path / "gen" / generation_id


def _writable(path: Path) -> None:
    for directory in [path, *[p for p in path.rglob("*") if p.is_dir()]]:
        directory.chmod(stat.S_IRWXU)
    for file in path.rglob("*"):
        if file.is_file():
            file.chmod(stat.S_IRUSR | stat.S_IWUSR)


def _times(frame: pd.DataFrame, column: str) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(frame[column])


def _hours(root: Path) -> pd.DatetimeIndex:
    values = np.load(root / "hours.npy")
    return pd.DatetimeIndex(values.view("datetime64[us]")).tz_localize("UTC")


# --------------------------------------------------------------------------------------------------
# the generation


def test_generation_layout_permissions_and_id(tmp_path):
    gen = make_fixture_store(tmp_path, **SMALL)
    facts = fixture_facts(**SMALL)

    assert gen.parent == tmp_path / "top40v9" / "gen"
    assert _files(gen) == _expected_files(mount=False)
    body = (gen / "manifest.json").read_bytes()
    assert hashlib.sha256(body).hexdigest() == gen.name  # the id is the manifest's sha256
    manifest = json.loads(body)
    assert manifest["kind"] == "generation"
    assert manifest["cut"] is None and manifest["parent"] is None
    assert manifest["policy_sha256"] == policy_sha256()
    assert manifest["oi_available_lag_minutes"] == POLICY.lifecycle.oi_available_lag_minutes
    assert manifest["benchmarks"] == {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}
    # The Parquet bytes, and so the id, depend on the writers: the manifest names them.
    assert manifest["libraries"] == LIBRARIES
    hours = _hours(gen)
    assert hours[0] == facts.start and hours[-1] == facts.end - HOUR
    assert (np.diff(hours.asi8) == 3_600_000_000).all()
    symbols = json.loads((gen / "symbols.json").read_text())
    assert symbols == sorted(symbols) == list(facts.symbols)
    assert manifest["shape"] == [len(hours), len(symbols)]
    for name in _expected_files(mount=False) - {"manifest.json"}:
        entry = manifest["files"][name]
        assert entry["sha256"] == hashlib.sha256((gen / name).read_bytes()).hexdigest()
        assert entry["bytes"] == (gen / name).stat().st_size
    # Every canonical input and receipt is bound by its digest; no absolute path is recorded.
    assert set(manifest["sources"]) == {f"{n}.parquet" for n in CANONICAL_NAMES} | {
        "receipts/fixture.json"
    }
    assert str(tmp_path) not in body.decode()
    # Files 0444, directories 0555.
    for path in [gen, *gen.rglob("*")]:
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == (0o555 if path.is_dir() else 0o444), path
    assert verify_generation(gen)["id"] == gen.name


def test_generation_arrays_and_tables_match_the_canonical_frames(tmp_path):
    gen = make_fixture_store(tmp_path, **SMALL)
    frames = fixture_frames(**SMALL)
    hours = _hours(gen)
    symbols = json.loads((gen / "symbols.json").read_text())

    bars = frames["bars_1h"]
    for field in BAR_FIELDS:
        wide = bars.pivot(index="open_time", columns="symbol", values=field)
        expected = wide.reindex(index=hours, columns=symbols).to_numpy(dtype=np.float64)
        np.testing.assert_array_equal(np.load(gen / f"bars/{field}.npy"), expected)
    volume = np.load(gen / "bars/volume.npy")
    np.testing.assert_array_equal(np.load(gen / "traded.npy"), np.nan_to_num(volume) > 0)
    assert np.load(gen / "traded.npy").dtype == np.bool_

    oi = frames["open_interest_1h"]
    oi = oi[oi["available_time"] < hours[-1] + HOUR]
    for field in OI_FIELDS:
        wide = oi.pivot(index="hour", columns="symbol", values=field)
        expected = wide.reindex(index=hours, columns=symbols).to_numpy(dtype=np.float64)
        np.testing.assert_array_equal(np.load(gen / f"oi/{field}.npy"), expected)

    for table in TABLES:
        stored = pd.read_parquet(gen / f"{table}.parquet")
        pd.testing.assert_frame_equal(stored, frames[table], check_exact=True)


def test_generation_id_is_deterministic(tmp_path):
    frames = fixture_frames(**SMALL)
    facts = fixture_facts(**SMALL)
    first = write_canonical(tmp_path / "a" / "canonical", frames)
    second = write_canonical(tmp_path / "elsewhere" / "deeper" / "canonical", frames)
    os.utime(second / "bars_1h.parquet", (1_000_000_000, 1_000_000_000))  # mtimes differ

    one = build_generation(first, tmp_path / "out-1", end=facts.end, start=facts.start)
    two = build_generation(second, tmp_path / "out-2", end=facts.end, start=facts.start)
    assert one == two
    for name in _files(tmp_path / "out-1" / one):
        a = (tmp_path / "out-1" / one / name).read_bytes()
        assert a == (tmp_path / "out-2" / two / name).read_bytes(), name
    # Building again into the same root is idempotent: same id, the frozen copy left as it was.
    assert build_generation(first, tmp_path / "out-1", end=facts.end, start=facts.start) == one
    assert [p.name for p in (tmp_path / "out-1").iterdir()] == [one]
    # A different end is a different generation.
    other = build_generation(first, tmp_path / "out-1", end=facts.end - WEEK, start=facts.start)
    assert other != one


def test_generation_holds_nothing_at_or_after_its_end(tmp_path):
    facts = fixture_facts(**SMALL)
    end = facts.start + 6 * WEEK  # the canonical frames run two more weeks
    gen = _build(tmp_path, fixture_frames(**SMALL), end=end)

    hours = _hours(gen)
    assert hours[-1] == end - HOUR
    assert json.loads((gen / "manifest.json").read_text())["end"].startswith("2021-02-15T00:00:00")
    for name in [*(f"bars/{f}.npy" for f in BAR_FIELDS), "traded.npy", "oi/oi.npy"]:
        assert np.load(gen / name).shape[0] == len(hours)
    oi = np.load(gen / "oi/oi.npy")
    assert np.isnan(oi[-1]).all()  # bucket end-1h becomes available at end + 10 min
    assert np.isfinite(oi[-2]).any()  # bucket end-2h was available at end - 50 min
    for table, column in TIME_COLUMN.items():
        frame = pd.read_parquet(gen / f"{table}.parquet")
        assert (_times(frame, column) < end).all(), table
    terminations = pd.read_parquet(gen / "terminations.parquet")
    assert facts.last_real_bar >= end and terminations.empty  # the termination is after the end
    membership = pd.read_parquet(gen / "membership.parquet")
    assert membership["week"].max() == end - WEEK


def _frames_with(**changes) -> dict[str, pd.DataFrame]:
    frames = fixture_frames(**SMALL)
    for name, change in changes.items():
        frames[name] = change(frames[name])
    return frames


def _late_oi(frame):
    frame = frame.copy()
    frame.loc[3, "available_time"] = frame.loc[3, "available_time"] + pd.Timedelta(minutes=1)
    return frame


def _wrong_exit_price(frame):
    return frame.assign(price=frame["price"] * 1.01)


def _orphan_exit(frame):
    return frame.assign(notice_id=pd.array(["nope"] * len(frame), dtype="str"))


def _stray_member(frame):
    frame = frame.copy()
    frame["symbol"] = frame["symbol"].replace({frame["symbol"].iloc[0]: "GHOSTUSDT"})
    return frame


def _unfloored_hour(frame):
    frame = frame.copy()
    frame.loc[0, "hour"] = frame.loc[0, "hour"] + HOUR
    return frame


def _unreal_bar(frame):
    frame = frame.copy()
    frame.loc[10, "low"] = frame.loc[10, "high"] * 1.5  # low above high, but the bar traded
    return frame


def _unsorted(frame):
    return frame.iloc[::-1].reset_index(drop=True)


def _tuesday_week(frame):
    frame = frame.copy()
    last = frame["week"] == frame["week"].max()
    frame.loc[last, "week"] = frame.loc[last, "week"] + pd.Timedelta(days=1)
    return frame


def _rank_gap(frame):
    frame = frame.copy()
    last = frame.index[frame["week"] == frame["week"].max()][-1]
    frame.loc[last, "rank"] += 1
    return frame


def _twice_in_a_week(frame):
    frame = frame.copy()
    frame.loc[1, "symbol"] = frame.loc[0, "symbol"]
    return frame


def _exit_before_its_notice(frames):
    facts = fixture_facts(**SMALL)
    minutes = frames["klines_1m_events"]
    early = facts.announced_at - HOUR
    first = minutes.loc[minutes["open_time"] >= early].iloc[0]  # the window's first minute
    frames["exits"] = frames["exits"].assign(
        exit_time=pd.DatetimeIndex([early]).as_unit("us"), price=first["open"]
    )
    return frames


def _ghost_funding(frame):
    frame = frame.copy()
    frame["symbol"] = frame["symbol"].replace({frame["symbol"].iloc[-1]: "ZZZGHOSTUSDT"})
    return frame.sort_values(["symbol", "funding_time"]).reset_index(drop=True)


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"open_interest_1h": _late_oi}, GenerationError),
        ({"exits": _wrong_exit_price}, GenerationError),
        ({"exits": _orphan_exit}, GenerationError),
        ({"membership": _stray_member}, GenerationError),
        ({"funding": _unfloored_hour}, GenerationError),
        ({"bars_1h": _unreal_bar}, GenerationError),
        ({"funding": _unsorted}, DatasetError),
        ({"terminations": _unsorted}, None),  # one row: unsorted is still sorted
        ({"membership": _tuesday_week}, GenerationError),
        ({"membership": _rank_gap}, GenerationError),
        ({"membership": _twice_in_a_week}, GenerationError),
        ({"funding": _ghost_funding}, GenerationError),
        ({"*": _exit_before_its_notice}, GenerationError),
    ],
    ids=[
        "oi-available-time",
        "exit-price",
        "orphan-exit",
        "member-without-bars",
        "funding-hour",
        "unreal-traded-bar",
        "unsorted-funding",
        "single-termination",
        "week-not-monday",
        "rank-gap",
        "twice-in-a-week",
        "funding-without-bars",
        "exit-before-notice",
    ],
)
def test_generation_refuses_inconsistent_inputs(tmp_path, changes, error):
    whole = changes.pop("*", None)
    frames = _frames_with(**changes)
    if whole is not None:
        frames = whole(frames)
    if error is None:
        _build(tmp_path, frames)
        return
    with pytest.raises(error):
        _build(tmp_path, frames)
    assert not (tmp_path / "gen").exists() or not any((tmp_path / "gen").iterdir())


def _funding_rows(symbol: str, times: list[pd.Timestamp]) -> pd.DataFrame:
    stamps = pd.DatetimeIndex(times).as_unit("us")
    return pd.DataFrame(
        {
            "funding_time": stamps,
            "hour": stamps.floor("h"),
            "symbol": pd.array([symbol] * len(times), dtype="str"),
            "rate": np.full(len(times), 1e-4),  # Binance's pre-launch placeholder rate
            "mark_price": np.full(len(times), np.nan),
            "interval_hours": np.full(len(times), 8.0),
            "source": pd.array(["archive"] * len(times), dtype="str"),
        }
    )


def _oi_rows(symbol: str, hours: list[pd.Timestamp]) -> pd.DataFrame:
    stamps = pd.DatetimeIndex(hours).as_unit("us")
    return pd.DataFrame(
        {
            "hour": stamps,
            "symbol": pd.array([symbol] * len(hours), dtype="str"),
            "oi": np.full(len(hours), 1.0),
            "oi_value": np.full(len(hours), 1.0),
            "n_obs": np.full(len(hours), 12, dtype=np.int64),
            "available_time": stamps + HOUR + LAG,
        }
    )


def _with_rows_outside_lives() -> tuple[dict[str, pd.DataFrame], dict[str, object]]:
    """The SMALL frames plus funding and OI rows before a late listing's first bar and after the
    terminated symbol's last real bar, and rows inside both bars' own hours that must stay."""

    facts = fixture_facts(**SMALL)
    frames = fixture_frames(**SMALL)
    late = max(facts.listings, key=facts.listings.get)  # first bar Tuesday 2021-02-02 16:00
    first, gone, last = facts.listings[late], facts.terminated, facts.last_real_bar
    eight = 8 * HOUR
    prelaunch = [first - k * eight for k in range(9, 0, -1)]  # 2021-01-30 16:00 .. 02-02 08:00
    stubs = [last + 2 * HOUR, last + 10 * HOUR, last + 18 * HOUR]
    inside_last = last + pd.Timedelta(milliseconds=1)  # in the last real bar's hour: charged
    funding = pd.concat(
        [
            frames["funding"],
            _funding_rows(late, prelaunch),
            _funding_rows(gone, [inside_last, *stubs]),
        ],
        ignore_index=True,
    )
    frames["funding"] = funding.sort_values(["symbol", "funding_time"]).reset_index(drop=True)
    oi = pd.concat(
        [
            frames["open_interest_1h"],
            _oi_rows(late, [first - 3 * HOUR, first - 2 * HOUR, first - HOUR]),
            _oi_rows(gone, [last + k * HOUR for k in range(1, 6)]),
        ],
        ignore_index=True,
    )
    frames["open_interest_1h"] = oi.sort_values(["symbol", "hour"]).reset_index(drop=True)
    # A zero-volume bar after the last real one: the life ends at the last *real* bar, so the OI
    # stub in this bar's hour is still outside it.
    bars = frames["bars_1h"]
    flat = bars[(bars["symbol"] == gone) & (bars["open_time"] == last)].copy()
    flat["open_time"] = flat["open_time"] + HOUR
    for column in ("open", "high", "low"):
        flat[column] = flat["close"]
    for column in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
        flat[column] = 0.0
    flat["trades"] = 0
    bars = pd.concat([bars, flat], ignore_index=True)
    frames["bars_1h"] = bars.sort_values(["symbol", "open_time"]).reset_index(drop=True)
    return frames, {
        "late": late,
        "first": first,
        "prelaunch": prelaunch,
        "gone": gone,
        "last": last,
        "inside_last": inside_last,
        "stubs": stubs,
    }


def test_funding_and_oi_outside_a_life_are_dropped_and_counted(tmp_path):
    """Ruling R-SNAPSHOT-PRELAUNCH-FUNDING: pre-launch placeholders and post-life stubs are
    never charged, so the generation drops them and counts them -- and an ``end`` between a
    symbol's first funding row and its first bar no longer trips the stray check."""

    facts = fixture_facts(**SMALL)
    frames, rows = _with_rows_outside_lives()
    gen = _build(tmp_path / "full", frames)
    manifest = json.loads((gen / "manifest.json").read_bytes())
    assert manifest["dropped"] == {
        "funding": {"before_first_bar": 9, "after_last_real_bar": 3},
        "open_interest_1h": {"before_first_bar": 3, "after_last_real_bar": 5},
    }
    funding = pd.read_parquet(gen / "funding.parquet")
    late = funding[funding["symbol"] == rows["late"]]
    assert late["hour"].min() == rows["first"]  # the event in the first bar's hour stays
    gone = funding[funding["symbol"] == rows["gone"]]
    assert gone["funding_time"].max() == rows["inside_last"]  # in the last real bar's hour
    expected = fixture_frames(**SMALL)["funding"]
    assert len(funding) == len(expected) + 1  # only the in-life addition survives
    oi = np.load(gen / "oi/oi.npy")
    symbols = json.loads((gen / "symbols.json").read_text())
    hours = _hours(gen)
    for symbol, outside in (
        (rows["late"], hours < rows["first"]),
        (rows["gone"], hours > rows["last"]),
    ):
        assert np.isnan(oi[outside, symbols.index(symbol)]).all()

    # An end between the pre-launch rows and the first bar: refused as stray before the ruling.
    end = facts.start + 4 * WEEK  # Monday 2021-02-01, a day before the first bar
    assert rows["prelaunch"][0] < end < rows["first"]
    early = _build(tmp_path / "early", frames, end=end)
    assert rows["late"] not in json.loads((early / "symbols.json").read_text())
    dropped = json.loads((early / "manifest.json").read_bytes())["dropped"]
    before = sum(t < end for t in rows["prelaunch"])
    assert before == 4 and dropped["funding"] == {"before_first_bar": 4, "after_last_real_bar": 0}
    assert dropped["open_interest_1h"] == {"before_first_bar": 0, "after_last_real_bar": 0}
    mount = make_fixture_mount(gen, end)
    assert json.loads((mount / "manifest.json").read_bytes())["dropped"] == {}


def test_generation_refuses_a_missing_input_and_an_output_inside_the_input(tmp_path):
    frames = fixture_frames(**SMALL)
    facts = fixture_facts(**SMALL)
    canonical = write_canonical(tmp_path / "canonical", frames)
    with pytest.raises(ValueError, match="inside"):
        build_generation(canonical, canonical / "gen", end=facts.end, start=facts.start)
    (canonical / "exits.parquet").unlink()
    with pytest.raises(GenerationError, match="exits"):
        build_generation(canonical, tmp_path / "gen", end=facts.end, start=facts.start)


def test_extra_tables_are_validated_like_datasets():
    frames = fixture_frames(**SMALL)
    for name in EXTRA_TABLES:
        assert validate_table(name, frames[name]) is frames[name]
    with pytest.raises(DatasetError, match="columns"):
        validate_table("exits", frames["exits"].drop(columns="price"))
    with pytest.raises(DatasetError, match="dtype"):
        validate_table("exits", frames["exits"].astype({"notice_id": object}))
    doubled = pd.concat([frames["exits"], frames["exits"]], ignore_index=True)
    with pytest.raises(DatasetError, match="duplicate"):
        validate_table("exits", doubled)
    broken = frames["terminations"].copy()
    broken.loc[0, "last_real_bar"] = pd.NaT
    with pytest.raises(DatasetError, match="null"):
        validate_table("terminations", broken)
    assert validate_table("bars_1h", frames["bars_1h"]) is frames["bars_1h"]


# --------------------------------------------------------------------------------------------------
# tamper evidence


def test_a_tampered_data_file_is_refused(tmp_path):
    gen = make_fixture_store(tmp_path, **SMALL)
    target = gen / "bars" / "close.npy"
    target.chmod(0o644)
    data = bytearray(target.read_bytes())
    data[-1] ^= 0x01
    target.write_bytes(bytes(data))
    with pytest.raises(GenerationError, match="bars/close.npy"):
        verify_generation(gen)
    with pytest.raises(GenerationError):
        CausalStore.open(gen)


def test_a_tampered_manifest_is_refused(tmp_path):
    gen = make_fixture_store(tmp_path, **SMALL)
    manifest = gen / "manifest.json"
    body = json.loads(manifest.read_bytes())
    body["shape"][1] += 0  # unchanged content, but rewritten pretty: not canonical
    manifest.chmod(0o644)
    manifest.write_text(json.dumps(body, indent=2, sort_keys=True))
    with pytest.raises(GenerationError, match="canonical"):
        verify_generation(gen)

    body["files"]["funding.parquet"]["bytes"] += 1  # canonical, but not the manifest it was
    manifest.write_bytes(json.dumps(body, sort_keys=True, separators=(",", ":")).encode())
    with pytest.raises(GenerationError, match="id"):
        verify_generation(gen)


def test_the_id_anchor_is_the_directory_name_or_an_expected_id(tmp_path):
    gen = make_fixture_store(tmp_path, **SMALL)
    original = gen.name
    gen.parent.chmod(0o755)
    renamed = gen.rename(gen.parent / "copy")
    with pytest.raises(GenerationError, match="expected_id"):
        verify_generation(renamed)
    assert verify_generation(renamed, expected_id=original)["id"] == original
    with pytest.raises(GenerationError, match="id"):
        verify_generation(renamed, expected_id="0" * 64)
    store = CausalStore.open(renamed, expected_id=original)
    assert store.id == original

    # An attacker who rewrites a file *and* its manifest entry, then renames the directory after
    # the new manifest, passes the name anchor; the id recorded elsewhere (A1, the freeze record)
    # is what refuses it.
    _writable(renamed)
    (renamed / "symbols.json").write_text(json.dumps(["BTCUSDT"]))
    body = json.loads((renamed / "manifest.json").read_bytes())
    content = (renamed / "symbols.json").read_bytes()
    body["files"]["symbols.json"].update(
        sha256=hashlib.sha256(content).hexdigest(), bytes=len(content)
    )
    forged = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    (renamed / "manifest.json").write_bytes(forged)
    forged_dir = renamed.rename(renamed.parent / hashlib.sha256(forged).hexdigest())
    with pytest.raises(GenerationError, match="id"):
        verify_generation(forged_dir, expected_id=original)


def test_opening_without_hashing_still_anchors_the_id(tmp_path):
    """``verify=False`` skips the hashing and nothing else: the id must still be the one the
    caller trusts (review round 1: a renamed copy of another generation opened under a real id)."""

    gen = make_fixture_store(tmp_path / "a", **SMALL)
    other = make_fixture_store(tmp_path / "b", n_symbols=9, weeks=8)  # another generation
    assert other.name != gen.name
    copy = tmp_path / "renamed-copy"
    shutil.copytree(other, copy)
    with pytest.raises(GenerationError, match="expected id"):
        CausalStore.open(copy, verify=False, expected_id=gen.name)  # someone else's id
    with pytest.raises(GenerationError, match="expected_id"):
        CausalStore.open(copy, verify=False)  # nothing anchors a renamed directory
    assert CausalStore.open(copy, verify=False, expected_id=other.name).id == other.name

    # A manifest rewritten in place, under its frozen name, is refused without any hashing.
    manifest = gen / "manifest.json"
    body = json.loads(manifest.read_bytes())
    body["policy_sha256"] = "0" * 64
    manifest.chmod(0o644)
    manifest.write_bytes(json.dumps(body, sort_keys=True, separators=(",", ":")).encode())
    with pytest.raises(GenerationError, match="directory name"):
        CausalStore.open(gen, verify=False)


def test_unmanifested_and_missing_files_are_refused(tmp_path):
    gen = make_fixture_store(tmp_path, **SMALL)
    gen.chmod(0o755)
    (gen / "holdout.parquet").write_bytes(b"leak")
    with pytest.raises(GenerationError, match="holdout.parquet"):
        verify_generation(gen)
    with pytest.raises(GenerationError, match="holdout.parquet"):
        CausalStore.open(gen, verify=False)  # the inventory is checked even without hashing
    (gen / "holdout.parquet").unlink()
    (gen / "exits.parquet").unlink()
    with pytest.raises(GenerationError, match="exits.parquet"):
        verify_generation(gen)


# --------------------------------------------------------------------------------------------------
# the IS mount


@pytest.fixture(scope="module")
def generation(tmp_path_factory) -> Path:
    return make_fixture_store(tmp_path_factory.mktemp("snapshot"), **SMALL)


def _cut() -> pd.Timestamp:
    """A Monday after the delisting notice (week 4) and before the termination (week 6)."""

    return fixture_facts(**SMALL).start + 5 * WEEK


def test_is_mount_holds_nothing_at_or_after_the_cut(generation):
    facts = fixture_facts(**SMALL)
    cut = _cut()
    assert facts.announced_at < cut <= facts.last_real_bar
    mount = make_fixture_mount(generation, cut)

    assert mount.parent == generation.parent.parent / "mounts"
    assert mount.name.startswith(MOUNT_PREFIX)
    body = (mount / "manifest.json").read_bytes()
    assert mount.name == MOUNT_PREFIX + hashlib.sha256(body).hexdigest()
    manifest = json.loads(body)
    assert manifest["kind"] == "mount" and manifest["parent"] == generation.name
    assert manifest["cut"] == manifest["end"] and manifest["cut"].startswith("2021-02-08T00:00:00")
    assert manifest["sources"] == {} and manifest["libraries"] == LIBRARIES
    assert _files(mount) == _expected_files(mount=True)  # no contracts: they carry later facts
    for path in [mount, *mount.rglob("*")]:
        assert stat.S_IMODE(path.stat().st_mode) == (0o555 if path.is_dir() else 0o444)

    hours = _hours(mount)
    assert hours[0] == facts.start and hours[-1] == cut - HOUR
    for name in [*(f"bars/{f}.npy" for f in BAR_FIELDS), "traded.npy"]:
        assert np.load(mount / name).shape[0] == len(hours)
    oi = np.load(mount / "oi/oi.npy")
    available = hours + HOUR + LAG
    assert np.isnan(oi[available >= cut]).all()
    assert np.isfinite(oi[available < cut]).any()
    for table, column in TIME_COLUMN.items():
        frame = pd.read_parquet(mount / f"{table}.parquet")
        assert (_times(frame, column) < cut).all(), table
    assert pd.read_parquet(mount / "terminations.parquet").empty
    assert len(pd.read_parquet(mount / "exits.parquet")) == 1

    frames = fixture_frames(**SMALL)
    members = frames["membership"]
    before = set(members.loc[members["week"] < cut, "symbol"])
    noticed = set(frames["notices"].loc[frames["notices"]["announced_at"] < cut, "symbol"])
    symbols = json.loads((mount / "symbols.json").read_text())
    assert symbols == sorted(before | noticed | {"BTCUSDT", "ETHUSDT"})
    late = [s for s, first in facts.listings.items() if first > cut - 2 * WEEK]
    assert late and not set(late) & set(symbols)  # listed too late to be a member before the cut


def test_mount_answers_exactly_as_the_generation_before_the_cut(generation):
    cut = _cut()
    mount = CausalStore.open(make_fixture_mount(generation, cut))
    full = CausalStore.open(generation)
    assert mount.cut == cut and full.cut is None
    instants = [*mount.weeks, *(cut - k * HOUR for k in (1, 2, 3, 7, 25, 170))]
    for t0 in instants:
        exposed = full.exposed_symbols(t0)
        assert mount.exposed_symbols(t0) == exposed
        symbols = sorted(exposed)
        for field in BAR_FIELDS:
            pd.testing.assert_frame_equal(
                mount.bars(field, t0, 2_000, symbols), full.bars(field, t0, 2_000, symbols)
            )
        for field in OI_FIELDS:
            pd.testing.assert_frame_equal(
                mount.open_interest(field, t0, 2_000, symbols),
                full.open_interest(field, t0, 2_000, symbols),
            )
        pd.testing.assert_frame_equal(mount.funding(t0, 90, symbols), full.funding(t0, 90, symbols))
        pd.testing.assert_frame_equal(mount.notices(t0), full.notices(t0))
        if t0 in mount.weeks:
            assert mount.membership(t0) == full.membership(t0)
            pd.testing.assert_frame_equal(
                mount.membership_history(t0, 52), full.membership_history(t0, 52)
            )


def test_a_symbol_noticed_before_it_joins_is_in_the_mount(tmp_path):
    facts = fixture_facts(**SMALL)
    late = max(facts.listings, key=facts.listings.get)  # listed in week 4, a member from week 6
    announced = facts.listings[late] + 2 * pd.Timedelta(days=1)
    frames = fixture_frames(**SMALL)
    notice = frames["notices"].iloc[[0]].copy()
    notice["notice_id"] = pd.array([f"adj-{late}-{announced:%Y%m%d%H%M}"], dtype="str")
    notice["symbol"] = pd.array([late], dtype="str")
    notice["announced_at"] = pd.DatetimeIndex([announced]).as_unit("us")
    frames["notices"] = (
        pd.concat([frames["notices"], notice], ignore_index=True)
        .sort_values(["notice_id", "symbol"])
        .reset_index(drop=True)
    )
    gen = _build(tmp_path, frames)
    cut = _cut()
    members = frames["membership"]
    assert late not in set(members.loc[members["week"] < cut, "symbol"]) and announced < cut
    mount = make_fixture_mount(gen, cut)
    assert late in json.loads((mount / "symbols.json").read_text())
    full, cut_store = CausalStore.open(gen), CausalStore.open(mount)
    for t0 in (announced.ceil("h") + HOUR, cut - HOUR):
        assert late in cut_store.exposed_symbols(t0)
        pd.testing.assert_frame_equal(
            cut_store.bars("close", t0, 500, [late]), full.bars("close", t0, 500, [late])
        )
    # A notice announced exactly at the cut is not before it: not in that mount, nor its symbol.
    assert announced == announced.floor("h")
    at_cut = make_fixture_mount(gen, announced)
    assert late not in set(pd.read_parquet(at_cut / "notices.parquet")["symbol"])
    assert late not in json.loads((at_cut / "symbols.json").read_text())
    after = make_fixture_mount(gen, announced + HOUR)
    assert late in set(pd.read_parquet(after / "notices.parquet")["symbol"])


def test_mount_refuses_requests_at_or_after_the_cut(generation):
    cut = _cut()
    store = CausalStore.open(make_fixture_mount(generation, cut))
    for t0 in (cut, cut + HOUR, cut + WEEK):
        with pytest.raises(CausalityError):
            store.bars("close", t0, 24, ["BTCUSDT"])
        with pytest.raises(CausalityError):
            store.open_interest("oi", t0, 24, ["BTCUSDT"])
        with pytest.raises(CausalityError):
            store.funding(t0, 7, ["BTCUSDT"])
        with pytest.raises(CausalityError):
            store.membership(t0)
        with pytest.raises(CausalityError):
            store.membership_history(t0, 4)
        with pytest.raises(CausalityError):
            store.notices(t0)
        with pytest.raises(CausalityError):
            store.exposed_symbols(t0)
        with pytest.raises(CausalityError):
            store.benchmark("BTC", "close", t0, 24)
    assert not store.bars("close", cut - HOUR, 24, ["BTCUSDT"]).empty


def test_mount_nulls_an_exit_price_that_filled_after_the_cut(tmp_path):
    facts = fixture_facts(**SMALL)
    frames = fixture_frames(**SMALL)
    minutes = frames["klines_1m_events"].copy()
    hour = facts.exit_time.floor("h")
    quiet = (minutes["open_time"] >= facts.exit_time) & (minutes["open_time"] < hour + HOUR)
    minutes.loc[quiet, ["trades"]] = 0  # nothing trades again before 11:00
    frames["klines_1m_events"] = minutes
    fill = minutes.loc[minutes["open_time"] == hour + HOUR, "open"].iloc[0]
    frames["exits"] = frames["exits"].assign(price=fill)
    gen = _build(tmp_path, frames)

    mount = make_fixture_mount(gen, hour + HOUR)
    at_fill = pd.read_parquet(mount / "exits.parquet")
    assert len(at_fill) == 1 and np.isnan(at_fill["price"].iloc[0])  # its minute is at the cut
    kept = pd.read_parquet(mount / "klines_1m_events.parquet")["open_time"]
    assert kept.max() == hour + HOUR - pd.Timedelta(minutes=1)  # the 11:00 minute is not kept
    after = pd.read_parquet(Path(make_fixture_mount(gen, hour + 2 * HOUR)) / "exits.parquet")
    assert after["price"].iloc[0] == fill
    before = pd.read_parquet(Path(make_fixture_mount(gen, hour)) / "exits.parquet")
    assert before.empty  # exit time 10:31:13 is after a 10:00 cut


def test_a_termination_reaches_a_mount_only_once_it_is_confirmable(generation, tmp_path):
    """Ruling R-MOUNT-TERMINATIONS: a last real bar becomes a no-notice termination only after
    ``TERMINATION_GAP_DAYS`` without a bar, so a mount keeps it only if
    ``last_real_bar + gap < cut``. The generation keeps every termination before its end."""

    last = fixture_facts(**SMALL).last_real_bar
    gap = pd.Timedelta(days=TERMINATION_GAP_DAYS)
    assert TERMINATION_GAP_DAYS == 7
    for cut, rows in (
        (last, 0),  # the last real bar opens at the cut
        (last + HOUR, 0),  # the bar is in the mount; that nothing follows it is not yet known
        (last + gap, 0),
        (last + gap + HOUR, 1),
        (last + pd.Timedelta(days=8), 1),
    ):
        mount = make_fixture_mount(generation, cut)
        terminations = pd.read_parquet(mount / "terminations.parquet")
        assert len(terminations) == rows, cut
        if rows:
            assert list(terminations["last_real_bar"]) == [last]
    assert len(pd.read_parquet(generation / "terminations.parquet")) == 1
    # The gap is a parameter: with none, the bar's own hour is enough.
    mount_id = build_is_mount(
        generation, tmp_path, cut=last + HOUR, termination_gap=pd.Timedelta(0)
    )
    no_gap = pd.read_parquet(tmp_path / f"{MOUNT_PREFIX}{mount_id}" / "terminations.parquet")
    assert list(no_gap["last_real_bar"]) == [last]
    with pytest.raises(ValueError, match="termination_gap"):
        build_is_mount(generation, tmp_path, cut=last + HOUR, termination_gap=-gap)


def test_a_mount_of_a_mount_holds_the_same_files(generation, tmp_path):
    cut = _cut()
    outer = make_fixture_mount(generation, cut)
    direct = make_fixture_mount(generation, cut - 2 * WEEK)
    nested_id = build_is_mount(outer, tmp_path / "nested", cut=cut - 2 * WEEK)
    nested = tmp_path / "nested" / f"{MOUNT_PREFIX}{nested_id}"
    assert json.loads((nested / "manifest.json").read_text())["parent"] == outer.name[3:]
    for name in _expected_files(mount=True) - {"manifest.json"}:
        assert (nested / name).read_bytes() == (direct / name).read_bytes(), name


def test_build_is_mount_validates_its_cut(generation, tmp_path):
    facts = fixture_facts(**SMALL)
    with pytest.raises(ValueError, match="whole hour"):
        build_is_mount(generation, tmp_path, cut=_cut() + pd.Timedelta(minutes=30))
    with pytest.raises(ValueError, match="after"):
        build_is_mount(generation, tmp_path, cut=facts.end + WEEK)
    with pytest.raises(ValueError, match="after"):
        build_is_mount(generation, tmp_path, cut=facts.start)
    with pytest.raises(TypeError):
        build_is_mount(generation, tmp_path, cut="2021-02-08")


# --------------------------------------------------------------------------------------------------
# the sealed partition


def _record(**overrides) -> FreezeRecord:
    fields = {
        "edition": POLICY.edition,
        "created_at": "2026-10-04T12:00:00Z",
        "finalists": ({"team": "team-01", "candidate_sha256": "a" * 64},),
        "policy_sha256": policy_sha256(),
        "a1_sha256": "1" * 64,
        "a2_sha256": "2" * 64,
        "generation_id": "3" * 64,
        "mount_id": "4" * 64,
        "salt_sha256": "5" * 64,
        "journal_head": "6" * 64,
    }
    fields.update(overrides)
    return FreezeRecord(**fields)


def test_sealed_partition_needs_a_valid_freeze_record(generation, tmp_path, monkeypatch):
    key = os.urandom(32)
    monkeypatch.setattr(freeze_record_module, "DEFAULT_KEY_PATH", tmp_path / "absent.key")
    path = tmp_path / "freeze.json"

    with pytest.raises(SealedAccessError, match="freeze record"):
        build_sealed_partition(generation, path, key=key)  # no record at all
    write_freeze_record(_record(generation_id=generation.name), path, key)
    with pytest.raises(SealedAccessError):
        build_sealed_partition(generation, path)  # no key passed, and no key file
    with pytest.raises(SealedAccessError):
        build_sealed_partition(generation, path, key=os.urandom(32))  # another key
    assert build_sealed_partition(generation, path, key=key) == generation.resolve()

    other = tmp_path / "other.json"
    write_freeze_record(_record(), other, key)  # a valid record, for another generation
    with pytest.raises(SealedAccessError, match="generation"):
        build_sealed_partition(generation, other, key=key)

    tampered = tmp_path / "tampered.json"
    tampered.write_text(path.read_text().replace("team-01", "team-02"))
    with pytest.raises(SealedAccessError):
        build_sealed_partition(generation, tampered, key=key)

    (tmp_path / "absent.key").write_bytes(key)  # the default key file now holds the key
    assert build_sealed_partition(generation, path) == generation.resolve()


def test_the_sealed_gate_raises_nothing_but_sealed_access_error(generation, tmp_path):
    """Review round 1: a non-ASCII tag (``hmac.compare_digest`` refuses it with TypeError) and a
    key given as ``str`` used to escape the gate as TypeError."""

    key = os.urandom(32)
    path = tmp_path / "freeze.json"
    write_freeze_record(_record(generation_id=generation.name), path, key)
    with pytest.raises(SealedAccessError, match="bytes"):
        build_sealed_partition(generation, path, key=key.hex())  # type: ignore[arg-type]
    stored = json.loads(path.read_text())
    for tag in ("é" * 64, "Z" * 64, "ab", 7):
        odd = tmp_path / f"odd-{len(str(tag))}-{type(tag).__name__}.json"
        payload = {**stored, "hmac_sha256": tag}
        text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
        odd.write_text(text)  # canonical bytes, so only the tag is wrong
        with pytest.raises(SealedAccessError, match="tag"):
            build_sealed_partition(generation, odd, key=key)


def test_the_sealed_gate_checks_the_policy_the_generation_was_built_under(generation, tmp_path):
    key = os.urandom(32)
    path = tmp_path / "freeze.json"
    other_policy = "7" * 64
    write_freeze_record(
        _record(generation_id=generation.name, policy_sha256=other_policy), path, key
    )
    with pytest.raises(SealedAccessError, match="policy"):
        build_sealed_partition(generation, path, key=key)


def test_sealed_partition_refuses_a_mount(generation, tmp_path):
    key = os.urandom(32)
    mount = make_fixture_mount(generation, _cut())
    path = tmp_path / "freeze.json"
    write_freeze_record(_record(generation_id=mount.name[3:]), path, key)
    with pytest.raises(SealedAccessError, match="generation"):
        build_sealed_partition(mount, path, key=key)


# --------------------------------------------------------------------------------------------------
# the shared fixture


def test_fixture_frames_are_canonical_and_their_facts_hold():
    frames = fixture_frames(**SMALL)
    facts = fixture_facts(**SMALL)
    for name, frame in frames.items():
        validate_table(name, frame)
        if name not in EXTRA_TABLES:
            validate_frame(name, frame)
    minutes = frames["klines_1m_events"]
    assert facts.exit_time == facts.announced_at + pd.Timedelta(
        minutes=POLICY.lifecycle.delisting_latency_minutes
    )
    zero = minutes.loc[minutes["open_time"] == facts.zero_trade_minute]
    assert zero["trades"].iloc[0] == 0 and facts.zero_trade_minute >= facts.exit_time
    fill = minutes.loc[minutes["open_time"] == facts.exit_fill_minute]
    assert fill["trades"].iloc[0] > 0 and fill["open"].iloc[0] == facts.exit_price
    assert frames["exits"]["price"].iloc[0] == facts.exit_price
    bars = frames["bars_1h"]
    delisted = bars.loc[bars["symbol"] == facts.delisted, "open_time"]
    assert delisted.max() < facts.settlement_at
    terminated = bars.loc[bars["symbol"] == facts.terminated, "open_time"]
    assert terminated.max() == facts.last_real_bar
    for symbol, first in facts.listings.items():
        assert bars.loc[bars["symbol"] == symbol, "open_time"].min() == first
    with pytest.raises(TypeError):  # the facts are cached: nothing in them may be mutable
        facts.listings["POISONUSDT"] = facts.start  # type: ignore[index]
    with pytest.raises(AttributeError):
        facts.listings._items = {}  # type: ignore[misc]
    assert "POISONUSDT" not in fixture_facts(**SMALL).listings
    assert dataclasses.asdict(facts)["listings"] == facts.listings  # asdict still works
    assert pickle.loads(pickle.dumps(facts.listings)) == facts.listings
    funding = frames["funding"]
    jittered = funding["funding_time"] != funding["hour"]
    assert jittered.any() and (funding["funding_time"] - funding["hour"] < HOUR).all()
    assert funding["mark_price"].isna().sum() == 1  # the funding hour inside the halt
    assert set(funding["interval_hours"]) == {4.0, 8.0}


def test_the_default_fixture_is_built_once_per_process(tmp_path):
    import time

    from tests.tournament import v9_fixtures

    make_fixture_store(tmp_path / "warm")  # builds (or reuses) the cached generation
    before = v9_fixtures._cached_generation.cache_info()
    started = time.perf_counter()
    gen = make_fixture_store(tmp_path / "copy")
    after = v9_fixtures._cached_generation.cache_info()
    assert (after.hits, after.misses) == (before.hits + 1, before.misses)  # copied, not rebuilt
    mount = make_fixture_mount(gen, "2021-06-07")
    # Typically ~0.25 s for the copy and the mount; this bound is a hang guard, not a benchmark.
    assert time.perf_counter() - started < 30.0
    store = CausalStore.open(mount)
    assert len(store.membership(pd.Timestamp("2021-05-31", tz="UTC"))) == POLICY.universe.size
    facts = fixture_facts()
    assert len(facts.symbols) == 45 and facts.end == pd.Timestamp("2022-02-28", tz="UTC")
    assert dataclasses.asdict(facts)["delisted"] is not None
