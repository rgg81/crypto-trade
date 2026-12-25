"""Exam B: the same market and books, but the weekly universe is the 40 coins below the top 40."""

from __future__ import annotations

import dataclasses

import pandas as pd
import pytest
from tests.fixtures.top40v9 import live_market as lm

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.store import ARRAYS, TABLES, CausalStore
from crypto_trade.tournament.v65.exam_b import EXAM_B_RULE, exam_b_generation, weekly_list

VISIBLE = "e39b36aab8388c073f6212ab1a20fe84726d94da194bd31811f6517c10e84478"
VISIBLE_B = "6be11eda74086ba7d07c88fabde94696e554637cfae27bf9dd3dc7174e6327e0"


@pytest.fixture
def exam_a(tmp_path):
    """A generation whose universe is the three largest of the seven synthetic coins."""
    rule = dataclasses.replace(POLICY.universe, size=3, persistence_rank=3)
    frames = lm.canonical_frames(lm.Market(now=lm.BASE_END), membership_rule=rule)
    return lm.build_generation_into(frames, tmp_path)


def test_the_rule_is_the_top_40_rule_with_a_pool_of_120():
    assert EXAM_B_RULE == dataclasses.replace(POLICY.universe, persistence_rank=120)
    assert (EXAM_B_RULE.size, POLICY.universe.persistence_rank) == (40, 60)


def test_exam_b_is_the_next_coins_on_the_same_market(exam_a, tmp_path):
    identity = exam_b_generation(exam_a, tmp_path / "out")
    a = CausalStore.open(exam_a, kind="generation")
    b = CausalStore.open(tmp_path / "out" / identity, kind="generation")
    top, below = a.raw_table("membership"), b.raw_table("membership")
    assert set(below["week"]) == set(top["week"])
    for week, rows in below.groupby("week"):
        members = top[top["week"] == week]
        assert set(rows["symbol"]) == set(a.symbols) - set(members["symbol"])
        assert list(rows["rank"]) == [1, 2, 3, 4]
        assert rows["median_quote_volume"].max() <= members["median_quote_volume"].min()
    for name in ARRAYS:  # shared bytes, not copies
        assert (b.root / f"{name}.npy").samefile(a.root / f"{name}.npy")
    for name in set(TABLES) - {"membership"}:
        pd.testing.assert_frame_equal(a.raw_table(name), b.raw_table(name))


def test_the_input_of_exam_b_reproduces_the_stored_top_list(exam_a):
    store = CausalStore.open(exam_a)
    stored = store.raw_table("membership")
    rule = dataclasses.replace(POLICY.universe, size=3, persistence_rank=3)
    rebuilt = weekly_list(store, list(stored["week"].unique()), rule=rule)
    pd.testing.assert_frame_equal(rebuilt, stored)


@pytest.mark.skipif(not (repo.generations_root() / VISIBLE).is_dir(), reason="needs shared data")
def test_the_real_top_40_is_reproduced_by_the_same_code():
    store = CausalStore.open(repo.generations_root() / VISIBLE, verify=False)
    stored = store.raw_table("membership")
    weeks = [pd.Timestamp(day, tz="UTC") for day in ("2021-05-17", "2022-05-09", "2024-08-05")]
    expected = stored[stored["week"].isin(weeks)].reset_index(drop=True)
    pd.testing.assert_frame_equal(weekly_list(store, weeks, rule=POLICY.universe), expected)


@pytest.mark.skipif(not (repo.generations_root() / VISIBLE_B).is_dir(), reason="needs shared data")
def test_the_real_exam_b_has_40_other_coins_every_week_from_2022():
    top, below = (
        CausalStore.open(repo.generations_root() / name, verify=False).raw_table("membership")
        for name in (VISIBLE, VISIBLE_B)
    )
    below = below[below["week"] >= "2022-01-01"]
    assert below.groupby("week").size().eq(40).all()
    assert below.merge(top, on=["week", "symbol"]).empty
