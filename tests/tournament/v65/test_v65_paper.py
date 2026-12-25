"""The paper desk: decisions are written down before the trade and never change afterwards."""

from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.engine import WeekBook
from crypto_trade.tournament.v9.sdk.api import Book, Position
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v65 import design as d
from crypto_trade.tournament.v65 import exam as e

sys.path.insert(0, str(d.ROOT / "tools"))
import v65_paper as p  # noqa: E402

MONDAY = pd.Timestamp("2027-01-04T00:00Z")
HOUR = pd.Timedelta(hours=1)
PLAN = {"start": MONDAY.isoformat(), "weights": {"a": 0.75, "b": 0.25}}


@pytest.fixture
def clock(monkeypatch):
    def at(when):
        now = pd.Timestamp(when)
        monkeypatch.setattr(p.pd.Timestamp, "now", staticmethod(lambda tz=None: now), raising=False)

    return at


def store(end, listed=True):
    return SimpleNamespace(end=pd.Timestamp(end), membership=lambda monday: ("coin",) * listed)


def fake(growth: dict, status="valid", weight=0.1):
    """An engine in which a book earns ``growth[name]`` every hour."""

    def replay(name, store, value, first, end):
        hours = pd.date_range(first + HOUR, end, freq="h")
        equity = pd.Series([1e5 * (1 + growth[name]) ** (i + 1) for i in range(len(hours))], hours)
        book = Book((Position("BTCUSDT", weight, 0.1),)) if status == "valid" else None
        weeks = [WeekBook(day, status, book) for day in pd.date_range(first, end, freq="W-MON")]
        simulation = SimpleNamespace(
            hourly_equity=equity, final_state=SimpleNamespace(halted=False)
        )
        return SimpleNamespace(stream=SimpleNamespace(weeks=weeks), simulation=simulation)

    return replay


BOOKS = {"reference": "reference", "b": "b", "a": "a"}
GROWTH = {"a": 1e-5, "b": -1e-5, "reference": 0.0}


def run(tmp_path, clock, now, **kwargs):
    clock(now)
    return p.cycle(store(pd.Timestamp(now).floor("h"), **kwargs), PLAN, BOOKS, tmp_path)


def saved(tmp_path):
    lines = (tmp_path / "decisions.jsonl").read_text().splitlines()
    return json.loads((tmp_path / "status.json").read_text()), [json.loads(x) for x in lines]


def test_the_catchup_starts_on_the_next_monday_and_never_in_the_past():
    earliest = "2026-12-28T00:00:00Z"
    for now, first in (
        ("2026-12-26T20:00Z", "2026-12-28"),
        ("2026-12-27T23:59Z", "2026-12-28"),
        ("2026-12-28T00:00Z", "2027-01-04"),
        ("2026-12-29T09:00Z", "2027-01-04"),
    ):
        assert p.first_monday(pd.Timestamp(now), earliest) == pd.Timestamp(first, tz="UTC")


def test_no_book_is_asked_before_the_weeks_coin_list_is_there():
    assert p.usable_end(store("2027-01-11T01:00Z", listed=False)) == pd.Timestamp(
        "2027-01-11", tz="UTC"
    )
    assert p.usable_end(store("2027-01-11T02:00Z")) == pd.Timestamp("2027-01-11T02:00Z")


def test_a_monday_is_decided_before_the_trade_and_checked_ever_after(
    tmp_path, clock, monkeypatch, capsys
):
    monkeypatch.setattr(p, "replay", fake(GROWTH))
    assert run(tmp_path, clock, "2027-01-03T10:20Z") == []
    assert not (tmp_path / "status.json").exists()
    assert run(tmp_path, clock, "2027-01-04T02:20Z") == []
    assert run(tmp_path, clock, "2027-01-11T05:20Z") == []
    now, decisions = saved(tmp_path)
    assert [x["book"] for x in decisions[:3]] == ["b", "a", "reference"]  # the members go first
    assert [x["before_trade"] for x in decisions] == [True] * 3 + [False] * 3
    hours = 7 * 24 + 5
    expected = 0.75 * (1 + 1e-5) ** hours + 0.25 * (1 - 1e-5) ** hours
    assert now["final"]["equity"] == pytest.approx(expected, rel=1e-12)
    assert now["final"]["state"] == "running" and len(now["final"]["daily"]) == 7
    p.status(PLAN, tmp_path)
    assert "| a | 75% | +0.17% |" in capsys.readouterr().out


def test_a_changed_decision_or_return_is_a_problem_and_changes_no_record(
    tmp_path, clock, monkeypatch
):
    monkeypatch.setattr(p, "replay", fake(GROWTH))
    run(tmp_path, clock, "2027-01-05T05:20Z")
    before = saved(tmp_path)
    monkeypatch.setattr(p, "replay", fake(GROWTH, weight=0.2))
    assert all("differently" in x for x in run(tmp_path, clock, "2027-01-06T05:20Z"))
    monkeypatch.setattr(p, "replay", fake({name: 1e-4 for name in GROWTH}))
    assert all("earlier returns" in x for x in run(tmp_path, clock, "2027-01-06T05:20Z"))
    after = saved(tmp_path)
    assert after[1] == before[1]
    assert after[0]["books"] == before[0]["books"] and after[0]["final"] == before[0]["final"]


def test_an_invalid_book_is_tried_again_until_the_trade_and_then_counts(
    tmp_path, clock, monkeypatch
):
    monkeypatch.setattr(p, "replay", fake(GROWTH, status="error"))
    assert len(run(tmp_path, clock, "2027-01-04T02:20Z")) == 3
    assert saved(tmp_path)[1] == []
    assert run(tmp_path, clock, "2027-01-04T05:20Z") == []
    now, decisions = saved(tmp_path)
    assert {x["status"] for x in decisions} == {"error"}
    assert now["books"]["a"]["stopped"] == "invalid book"


def test_a_feed_that_stopped_is_a_problem(tmp_path, clock, monkeypatch):
    monkeypatch.setattr(p, "replay", fake(GROWTH))
    clock("2027-01-06T12:00Z")
    assert "behind" in p.cycle(store("2027-01-06T01:00Z"), PLAN, BOOKS, tmp_path)[0]


def test_losing_15_percent_from_a_peak_fails_the_final_book(tmp_path, clock, monkeypatch):
    monkeypatch.setattr(p, "replay", fake({"a": -2e-3, "b": -2e-3, "reference": 0.0}))
    run(tmp_path, clock, "2027-01-08T05:20Z")
    assert saved(tmp_path)[0]["final"]["state"] == "failed"


class AsOf(CausalStore):
    """The visible data as the live store would have shown it at ``now``."""

    now = pd.Timestamp("2024-10-07T02:00Z")
    end = property(lambda self: self.now)


@pytest.mark.skipif(
    not (repo.generations_root() / d.load()["data"]["visible"]["exam_a"]).is_dir()
    or 19 not in os.sched_getaffinity(0),
    reason="needs the shared data and organizer CPU 19",
)
def test_the_desk_and_the_holdout_exam_agree_on_real_data(tmp_path, clock):
    value = d.load()
    root = repo.generations_root() / value["data"]["visible"]["exam_a"]
    live, whole = AsOf.open(root, verify=False), CausalStore.open(root, verify=False)
    book = (p.holdout.controls.STRATEGY, p.field.KIT, {"book": "mix"})
    plan = {"start": "2024-09-30T00:00:00+00:00", "weights": {"mix": 1.0}}
    for now in ("2024-10-07T02:20Z", "2024-10-10T00:20Z"):
        clock(now)
        live.now = pd.Timestamp(now).floor("h")
        assert p.cycle(live, plan, {"mix": book}, tmp_path) == []
    now, decisions = saved(tmp_path)
    assert [x["before_trade"] for x in decisions] == [False, True]
    assert all(len(x["positions"]) > 10 for x in decisions)
    period = {"start": "2024-09-30T00:00:00Z", "end": "2024-10-10T00:00:00Z"}
    worker = p.WorkerSpec(
        d.ROOT / ".venv/bin/python", book[1], "bwrap", cpus=(19,), sdk_package="t62sdk"
    )
    exam = e.exam(book[0], book[2], whole, value, worker=worker, period=period)
    assert now["books"]["mix"]["daily"] == pytest.approx(exam["daily"].tolist(), abs=1e-12)
    assert any(now["books"]["mix"]["daily"])
