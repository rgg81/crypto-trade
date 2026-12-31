"""The hidden periods from the field's files to the verdict, on short pieces of the visible data."""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v73 import design as d

sys.path.insert(0, str(d.ROOT / "tools"))
import v73_tests as t  # noqa: E402

has_data = (repo.generations_root() / d.store_id("futures")).is_dir()
engine = pytest.mark.skipif(
    not has_data or 19 not in os.sched_getaffinity(0), reason="needs the shared data and CPU 19"
)


@pytest.fixture
def field_files(tmp_path, monkeypatch):
    """The field's output: one team with a choice, one whose last round failed, one with none."""

    monkeypatch.setattr(t.field, "STATE", tmp_path / "state")
    monkeypatch.setattr(t.field, "TEAMS", ["team-01", "team-02", "team-03"])
    valid = {"team-01": [1, 1, 1], "team-02": [1, 1, 0], "team-03": [0, 0, 0]}
    for team, rounds in valid.items():
        for number, good in enumerate(rounds, 1):
            folder = tmp_path / f"state/field/{team}/r{number}"
            (folder / "book").mkdir(parents=True)
            (folder / "result.json").write_text(json.dumps({"valid": bool(good)}))
            (folder / "book/strategy.py").write_text(f"# {team} {number}\n")
            shutil.copy(t.field.KIT / "templates/configuration.json", folder)
    (tmp_path / "state/field/team-01/r3/final.json").write_text('{"round": 1}')
    ideas = {team: {"title": team} for team in valid}
    (tmp_path / "state/field/ideas.json").write_text(json.dumps(ideas))
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def test_the_books_are_fixed_once_and_cannot_change(field_files):
    t.enter(field_files)
    fixed = json.loads((field_files / "entries.json").read_text())["books"]
    assert {team: b["round"] for team, b in fixed.items()} == {"team-01": 1, "team-02": 2}
    assert [b["chosen_by_team"] for b in fixed.values()] == [True, False]
    assert set(t.entered(field_files)) == {"team-01", "team-02"}
    with pytest.raises(SystemExit, match="already fixed"):
        t.enter(field_files)
    (field_files / "entries/team-02/strategy.py").write_text("# better\n")
    with pytest.raises(SystemExit, match="team-02's book changed"):
        t.entered(field_files)


def test_a_field_that_is_not_finished_cannot_enter(field_files):
    (t.field.STATE / "field/team-02/r3/result.json").unlink()
    with pytest.raises(SystemExit, match="team-02 has not finished"):
        t.enter(field_files)


def test_the_final_book_and_its_visible_volatility():
    days = pd.date_range("2021-01-18", periods=400, tz="UTC")
    rng = np.random.default_rng(5)
    daily = {name: pd.Series(rng.normal(0, 0.005, 400), days) for name in ("a", "b", "c")}
    results = {
        "a": {"joins": True, "unique": 1.0},
        "b": {"joins": True, "unique": 1.0},
        "c": {"joins": False, "unique": -1.0},
    }
    found = t.final_book(results, daily)
    assert set(found["shares"]) == {"a", "b"} and sum(found["shares"].values()) == pytest.approx(1)
    single = t.verdict.visible_volatility(daily["a"])
    assert found["volatility"] == pytest.approx(single / 2**0.5, rel=0.1)
    assert t.final_book({"c": results["c"]}, daily)["volatility"] is None


@engine
def test_both_periods_run_end_to_end_and_resume(tmp_path, monkeypatch):
    value = copy.deepcopy(d.load())
    pieces = ("2023-01-02", "2023-02-06"), ("2023-02-06", "2023-03-06")
    for part, piece in zip(("holdout", "catchup"), pieces):
        value["calendar"][part] = {k: f"{x}T00:00:00Z" for k, x in zip(("start", "end"), piece)}
    periods = [t.Period(part, tmp_path, value) for part in ("holdout", "catchup")]
    books = {name: t.controls()[name] for name in ("random-01", "random-02", "short")}
    for period in periods:
        for name, book in books.items():
            period.run(name, book)
    short = periods[0].joins("short")
    assert set(short) == {"joins", "failed", "sharpe", "unique"} and short["sharpe"] < 0
    line = t.luck(periods, ["random-01", "random-02"])
    shares = {"random-01": 0.5, "random-02": 0.5}
    found = t.verdict.proof(*(p.combined(shares) for p in periods), volatility=0.05, luck=line)
    assert found["verdict"] in ("proven", "positive", "failed") and np.isfinite(line)
    equity = periods[1].equity("random-01")
    assert equity.index[-1] == pd.Timestamp("2023-03-06", tz="UTC")
    monkeypatch.setattr(t.exam, "replay", None)  # kept: a second look replays nothing
    periods[0].run("short", books["short"])
