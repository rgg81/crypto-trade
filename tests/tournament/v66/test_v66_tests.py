"""Both hidden tests from the field's files to the verdict, on short pieces of the visible data."""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v66 import design as d
from crypto_trade.tournament.v66 import verdict

sys.path.insert(0, str(d.ROOT / "tools"))
import v66_tests as t  # noqa: E402

from crypto_trade.tournament.v9 import data_repository as repo  # noqa: E402

IDS = json.loads((d.HOME / "data.json").read_text())
has_data = (repo.generations_root() / IDS["visible"]).is_dir()
engine = pytest.mark.skipif(
    not has_data or 19 not in os.sched_getaffinity(0), reason="needs the shared data and CPU 19"
)


@pytest.fixture
def field_files(tmp_path, monkeypatch):
    """The field's output for two teams: one with a choice, one whose last round failed."""

    monkeypatch.setattr(t.field, "STATE", tmp_path / "state")
    monkeypatch.setattr(t.field, "TEAMS", ["team-01", "team-02", "team-03"])
    configuration = t.field.KIT / "templates/configuration.json"
    valid = {"team-01": [1, 1, 1], "team-02": [1, 1, 0], "team-03": [0, 0, 0]}
    for team, rounds in valid.items():
        for number, good in enumerate(rounds, 1):
            folder = tmp_path / f"state/field/{team}/r{number}"
            (folder / "book").mkdir(parents=True)
            (folder / "result.json").write_text(json.dumps({"valid": bool(good)}))
            (folder / "book/strategy.py").write_text(f"# {team} {number}\n")
            shutil.copyfile(configuration, folder / "configuration.json")
    (tmp_path / "state/field/team-01/r3/final.json").write_text('{"round": 1}')
    return tmp_path / "home"


def test_the_books_are_fixed_once_and_cannot_change(field_files):
    field_files.mkdir()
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
    field_files.mkdir()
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
    found = t.choose(results, daily)
    assert set(found["shares"]) == {"a", "b"} and sum(found["shares"].values()) == pytest.approx(1)
    single = verdict.visible_volatility(daily["a"])
    assert found["volatility"] == pytest.approx(single / 2**0.5, rel=0.1)
    assert t.choose({"c": results["c"]}, daily)["volatility"] is None


def test_a_comparison_book_that_never_trades_does_not_stop_the_others(monkeypatch):
    tests = object.__new__(t.Tests)
    tests.design = d.load()
    start, end = d.interval(tests.period("era_top"))
    flat = pd.Series(1.0, pd.date_range(start, end, freq="h"))
    monkeypatch.setattr(tests, "in_era", lambda *_: flat, raising=False)
    assert tests.prove({}, {"carry": 1.0}, None)["verdict"] == "never traded"


@engine
def test_both_tests_run_end_to_end_and_resume(tmp_path):
    value = copy.deepcopy(d.load())
    short = {"start": "2024-01-01T00:00:00Z", "end": "2024-02-05T00:00:00Z"}
    value["calendar"] |= {"hidden": short, "era": short}
    ids = dict.fromkeys(("hidden", "era_top", "era_next"), IDS["visible"])
    tests = t.Tests(tmp_path, value, ids)
    book = t.controls()["momentum"]
    joined = tests.join("momentum", book)
    assert set(joined) == {"joins", "failed", "sharpe", "unique"}
    assert [p.stem for p in (tmp_path / "hidden").glob("*.json")] == ["momentum"]

    found = tests.prove({"momentum": book}, {"momentum": 1.0}, 0.1)
    assert found["sharpe"] == pytest.approx(joined["sharpe"], abs=0.05)  # same coins, less money
    assert len(found["daily"]) == 35 and "confidence" in found["failed"]
    equity = tests.run("era_top", "momentum")
    assert equity.index[-1] == pd.Timestamp(short["end"])
    # kept: a second look replays nothing
    t.exam.replay, original = None, t.exam.replay
    try:
        assert tests.prove({"momentum": book}, {"momentum": 1.0}, 0.1) == found
    finally:
        t.exam.replay = original
