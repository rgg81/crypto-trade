"""V65 step 1: the shared repository holds a real top 40, not a list of survivors."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from tests.fixtures.top40v9 import live_market as lm

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.desk import live_append
from crypto_trade.tournament.v9.snapshot import freeze_forward
from crypto_trade.tournament.v9.store import ARRAYS, CausalStore, verify_root

CORRECT = "9b69b2cc3bab28970c414327d6df6fed1952cbe122dd299a9ed4a4d87869670a"
CURRENT = "a51f2dae5bf535c16bbb56aa64be6575eef06fafffe9c44b9c8c4e3a1ab94438"
VISIBLE = "e39b36aab8388c073f6212ab1a20fe84726d94da194bd31811f6517c10e84478"  # 2020 to 2024-12-30
SURVIVORS_ONLY = "3766c1c651119b7e427e18929f693bf24bbe7b9dd8663edffbcca1015c32bbe0"

on_tournament_machine = pytest.mark.skipif(
    not (repo.generations_root() / SURVIVORS_ONLY).is_dir(),
    reason="needs the shared market-data repository of the tournament machine",
)


def universe_problems(generation_id: str) -> list[str]:
    root = repo.generations_root() / generation_id
    verify_root(root, expected_id=generation_id)  # re-hashes every file
    members = pd.read_parquet(root / "membership.parquet", columns=["week", "symbol"])
    exits = pd.read_parquet(root / "exits.parquet")
    problems = []
    short = members[members.week >= "2021-01-18"].groupby("week").size()  # 40 coins exist from here
    short = short[short != 40]
    if len(short):
        problems.append(f"{len(short)} weeks without 40 members, lowest {short.min()}")
    april_2022 = members[(members.week >= "2022-04-01") & (members.week < "2022-05-01")]
    if "LUNAUSDT" not in set(april_2022.symbol):
        problems.append("LUNAUSDT is not a member in April 2022")
    if exits.empty:
        problems.append("no coin was ever delisted while held")
    return problems


@on_tournament_machine
@pytest.mark.parametrize("generation_id", [CORRECT, CURRENT, VISIBLE])
def test_correct_generations_are_shared_and_verified(generation_id):
    assert generation_id in repo.load_index()
    assert universe_problems(generation_id) == []


@on_tournament_machine
def test_the_check_catches_the_survivor_list():
    assert len(universe_problems(SURVIVORS_ONLY)) == 3
    with pytest.raises(ValueError, match="must not be used"):
        repo.resolve_generation(SURVIVORS_ONLY)


@on_tournament_machine
def test_the_visible_generation_holds_nothing_from_the_holdout():
    store = CausalStore.open(repo.generations_root() / VISIBLE, verify=False)
    horizon = pd.Timestamp("2024-12-30", tz="UTC")
    assert store.end == horizon
    for name, column in (("funding", "funding_time"), ("notices", "announced_at")):
        assert store.raw_table(name)[column].max() < horizon


@on_tournament_machine
def test_the_live_store_is_current():
    store = repo.live_store(pd.Timestamp.now(tz="UTC").floor("h") - 3 * HOUR)
    assert store.raw_table("membership").groupby("week").size().eq(40).all()


HOUR = pd.Timedelta(hours=1)


@pytest.fixture
def live(tmp_path, monkeypatch):
    """A live store forty hours past its generation. A coin was listed in between whose name sorts
    first, while the live store keeps it last."""
    monkeypatch.setattr(lm, "NEW_LISTING", "A0USDT")
    market = lm.Market(now=lm.BASE_END + 40 * HOUR + pd.Timedelta(minutes=5))
    generation = lm.generation(tmp_path)
    with market.proxy_client() as proxy:
        live_append.append_live(
            generation, tmp_path / "live", proxy=proxy, now=market.now, clock=lambda: market.now
        )
    return tmp_path / "live"


def test_a_snapshot_is_the_live_store_before_its_end(live, tmp_path):
    end = lm.BASE_END + 36 * HOUR
    identity = freeze_forward(live, tmp_path / "out", end=end)
    frozen = CausalStore.open(tmp_path / "out" / identity, kind="generation")
    source = CausalStore.open(live, verify="appendlog")
    assert frozen.end == end < source.end
    rows = len(frozen.hours)
    assert lm.NEW_LISTING in frozen.symbols and lm.NEW_LISTING == source.symbols[-1]
    columns = [source.symbols.index(symbol) for symbol in frozen.symbols]
    for name in ARRAYS:
        expected = np.array(source.raw_array(name)[:rows, columns])
        if name.startswith("oi/"):
            expected[-1:] = np.nan  # published after the snapshot's end
        np.testing.assert_array_equal(frozen.raw_array(name), expected)
    assert np.isfinite(frozen.raw_array("bars/close")[-1]).any()
    times = {"funding": "funding_time", "membership": "week", "notices": "announced_at"}
    for name, column in times.items():
        table = source.raw_table(name)
        kept = table[table[column] < end].reset_index(drop=True)
        pd.testing.assert_frame_equal(frozen.raw_table(name), kept)
    assert freeze_forward(live, tmp_path / "out", end=end) == identity


def test_a_snapshot_cannot_end_after_its_data(live, tmp_path):
    with pytest.raises(ValueError, match="outside the live store's hours"):
        freeze_forward(live, tmp_path / "out", end=lm.BASE_END + 41 * HOUR)


def test_a_defective_generation_is_refused_with_its_reason(live, tmp_path, monkeypatch):
    monkeypatch.setenv("CRYPTO_DATA_ROOT", str(tmp_path / "shared"))
    good = freeze_forward(live, repo.generations_root(), end=lm.BASE_END + 6 * HOUR)
    bad = freeze_forward(live, repo.generations_root(), end=lm.BASE_END + 5 * HOUR)
    for identity in (good, bad):
        repo.register_generation(repo.generations_root() / identity)
    repo.mark_defective(bad, "survivors only")
    with pytest.raises(ValueError, match="survivors only"):
        repo.resolve_generation(bad)
    repo.register_generation(repo.generations_root() / bad)  # registering again keeps the mark
    with pytest.raises(ValueError, match="survivors only"):
        repo.resolve_generation(bad)
    assert repo.resolve_generation(good).name == good


def test_a_stale_live_store_is_refused(live, tmp_path, monkeypatch):
    monkeypatch.setenv("CRYPTO_DATA_ROOT", str(tmp_path / "shared"))
    repo.repo_root().mkdir()
    repo.set_live_store(live)
    end = CausalStore.open(live, verify="appendlog").end
    assert repo.live_store(end).end == end
    with pytest.raises(ValueError, match="do not trade on it"):
        repo.live_store(end + HOUR)


def test_a_coin_listed_after_the_end_is_not_in_the_snapshot(live, tmp_path):
    identity = freeze_forward(live, tmp_path / "out", end=lm.BASE_END + 6 * HOUR)
    frozen = CausalStore.open(tmp_path / "out" / identity, kind="generation")
    assert lm.NEW_LISTING not in frozen.symbols
    assert lm.NEW_LISTING not in set(frozen.raw_table("contracts")["symbol"])
