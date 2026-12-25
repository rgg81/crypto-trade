"""The holdout tool: books are fixed first, cannot change after, and all are shown."""

from __future__ import annotations

import json
import sys

import pytest

from crypto_trade.tournament.v65 import design as d

sys.path.insert(0, str(d.ROOT / "tools"))
import v65_holdout as h  # noqa: E402


@pytest.fixture
def played(tmp_path, monkeypatch):
    """Twelve teams with three rounds each. Team-02 chose round 2; team-03 never had a valid one."""

    monkeypatch.setattr(h.field, "STATE", tmp_path)
    for team in h.field.TEAMS:
        for n in range(1, 4):
            folder = tmp_path / "field" / team / f"r{n}"
            (folder / "book").mkdir(parents=True)
            (folder / "book/strategy.py").write_text(f"# {team} {n}")
            (folder / "configuration.json").write_text(json.dumps({"n": n}))
            (folder / "result.json").write_text(json.dumps({"valid": team != "team-03"}))
    (tmp_path / "field/team-02/r3/final.json").write_text('{"round": 2}')
    (tmp_path / "field/team-04/r3/final.json").write_text("round 2")
    return tmp_path


def test_the_entered_books_are_the_chosen_ones_and_cannot_change(played):
    home = played / "home"
    fixed = {"books": h.entries(home)}
    assert fixed["books"]["team-02"]["round"] == 2 and fixed["books"]["team-02"]["chosen_by_team"]
    assert fixed["books"]["team-03"] is None
    assert fixed["books"]["team-04"]["round"] == 3  # its file could not be read
    found = h.books(fixed, home)
    assert "team-03" not in found and len(found) == 11 + 46
    assert found["team-02"][2] == {"n": 2}
    (home / "entries/team-02/strategy.py").write_text("better now")
    with pytest.raises(SystemExit, match="changed after"):
        h.books(fixed, home)


def test_an_unfinished_field_cannot_be_frozen(played):
    (played / "field/team-07/r2/result.json").unlink()
    with pytest.raises(SystemExit, match=r"team-07 has not finished rounds \[2\]"):
        h.entries(played / "home")


def test_the_holdout_cannot_be_frozen_before_it_ends(monkeypatch):
    before = h.pd.Timestamp("2026-12-21T01:00Z")
    monkeypatch.setattr(h.pd.Timestamp, "now", staticmethod(lambda tz=None: before), raising=False)
    with pytest.raises(SystemExit, match="not over yet"):
        h.freeze()


def test_the_table_shows_every_book_with_its_reason(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(h, "OUT", tmp_path)
    good = dict(advances=True, score=1.0, exam_a=1.2, exam_b=0.8, failed=[], stopped=[None, None])
    good |= dict(conditions={"crash": 0.1}, visible_volatility=0.1)
    bad = good | dict(
        advances=False, score=0.9, failed=["loss in crash"], stopped=[None, "invalid book"]
    )
    idle = dict(advances=False, score=None, failed=["never traded"], visible_volatility=0.0)
    for name, r in {"team-01": good, "team-02": bad, "team-03": idle, "random-01": good}.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(r))
    h.table()
    shown = capsys.readouterr().out
    assert "| team-02 | +0.90" in shown and "loss in crash" in shown and "never traded" in shown
    assert "| next: invalid book |" in shown
    assert "1 of 1" in shown and "{'team-01': 1.0}" in shown
