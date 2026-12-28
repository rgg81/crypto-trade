"""The paper desk: weekly accounts of two teams, whose past never changes."""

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
from crypto_trade.tournament.v66 import design as d
from crypto_trade.tournament.v66 import exam as e

sys.path.insert(0, str(d.ROOT / "tools"))
import v66_paper as p  # noqa: E402

MONDAY = pd.Timestamp("2027-01-04T00:00Z")
HOUR = pd.Timedelta(hours=1)
BOOKS = {"team-01": "team-01", "team-02": "team-02"}
GROWTH = {"team-01": 1e-5, "team-02": -2e-5}


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """Run the desk at a time, with books that earn ``growth[name]`` every hour."""

    def run(now, growth=GROWTH, broken=(), weight=0.1, end=None):
        def replay(name, store, value, first, end):
            hours = pd.date_range(first + HOUR, end, freq="h")
            equity = pd.Series(
                [1e5 * (1 + growth[name]) ** (i + 1) for i in range(len(hours))], hours
            )
            book = Book((Position("BTCUSDT", weight, 0.1),))
            state = ("error", None) if name in broken else ("valid", book)
            weeks = [WeekBook(day, *state) for day in pd.date_range(first, end, freq="W-MON")]
            simulation = SimpleNamespace(
                hourly_equity=equity, final_state=SimpleNamespace(halted=False)
            )
            return SimpleNamespace(stream=SimpleNamespace(weeks=weeks), simulation=simulation)

        now = pd.Timestamp(now)
        monkeypatch.setattr(p.shared, "replay", replay)
        monkeypatch.setattr(p.pd.Timestamp, "now", staticmethod(lambda tz=None: now), raising=False)
        end = pd.Timestamp(end) if end else now.floor("h")
        store = SimpleNamespace(end=end, membership=lambda monday: ("coin",))
        problems = p.cycle(store, MONDAY, BOOKS, tmp_path)
        path = tmp_path / "status.json"
        return problems, json.loads(path.read_text()) if path.exists() else None

    return run


def test_nothing_happens_before_the_first_monday(desk, tmp_path, capsys):
    assert desk("2027-01-03T10:20Z") == ([], None)
    p.status(MONDAY, tmp_path)
    assert "no results yet: the desk starts on 2027-01-04" in capsys.readouterr().out


def test_two_accounts_and_half_of_the_money_on_each(desk, tmp_path, capsys):
    assert desk("2027-01-04T04:30Z")[0] == []
    problems, now = desk("2027-01-11T04:30Z")
    assert problems == [] and [len(a["weeks"]) for a in now["accounts"].values()] == [2, 2]
    hours = 7 * 24 + 4
    expected = ((1 + 1e-5) ** hours + (1 - 2e-5) ** hours) / 2
    assert now["both"]["equity"] == pytest.approx(expected, rel=1e-12)
    assert len(now["both"]["daily"]) == 7
    p.status(MONDAY, tmp_path)
    assert "| half each | -0.09% |" in capsys.readouterr().out


def test_the_past_never_changes(desk):
    before = desk("2027-01-11T04:30Z")[1]
    for change, why in (
        ({"weight": 0.2}, "decision"),
        ({"growth": dict.fromkeys(BOOKS, 1e-4)}, "returns"),
    ):
        problems, after = desk("2027-01-18T04:30Z", **change)
        assert len(problems) == 2 and all(why in x for x in problems)
        assert after["accounts"] == before["accounts"] and after["both"] == before["both"]


def test_a_team_without_a_valid_book_is_a_problem_and_never_a_cash_week(desk):
    before = desk("2027-01-04T04:30Z")[1]
    problems, after = desk("2027-01-11T04:30Z", broken=["team-02"])
    assert len(problems) == 1 and "no valid book for 2027-01-04" in problems[0]
    assert after["accounts"]["team-02"] == before["accounts"]["team-02"]
    assert after["both"] == before["both"] and len(after["accounts"]["team-01"]["weeks"]) == 2
    assert desk("2027-01-11T04:50Z")[0] == []  # the retry repairs it


def test_a_feed_that_stopped_is_a_problem(desk):
    assert "behind" in desk("2027-01-06T12:00Z", end="2027-01-06T01:00Z")[0][0]


@pytest.mark.skipif(
    not (
        repo.generations_root() / json.loads((d.HOME / "data.json").read_text())["visible"]
    ).is_dir()
    or 19 not in os.sched_getaffinity(0),
    reason="needs the shared data and CPU 19",
)
@pytest.mark.parametrize("team", p.TEAMS)
def test_the_desk_and_the_tournament_agree_on_real_data(team):
    period = {"start": "2024-09-30T00:00:00Z", "end": "2024-10-14T00:00:00Z"}
    first, end = d.interval(period)
    market = e.store(json.loads((d.HOME / "data.json").read_text())["visible"])
    book, value = p.v66_tests.entered()[team], d.load()
    found, equity = p.account(book, market, first, end, None)
    exam = e.replay(*book, market, value | {"calendar": {"visible": period}}, "visible")
    assert equity.to_numpy() == pytest.approx(exam["equity"].to_numpy(), abs=1e-12)
    assert len(found["weeks"]) == 2 and any(found["daily"])
