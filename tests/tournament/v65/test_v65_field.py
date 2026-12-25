"""The field runner's decisions: what a team is told, what is refused, which book is entered."""

from __future__ import annotations

import json
import re
import shutil
import sys
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v65 import design as d

sys.path.insert(0, str(d.ROOT / "tools"))
import run_v65_field as field  # noqa: E402

STORE = SimpleNamespace(symbols=["BTCUSDT", "DOGEUSDT", "BANDUSDT"])


def test_every_team_gets_a_family_a_direction_and_no_hidden_information():
    assert len(field.TEAMS) == d.load()["field"]["teams"]
    for team in field.TEAMS:
        for number in range(1, 6):
            text = field.prompt(team, number, 90)
            assert f"--family {field.FAMILY[team]}" in text and "90 minutes" in text
            assert not re.search(r"\bV\d\d\b|202\d|(?i:holdout|catchup)|team-\d", text)
            assert ("final.json" in text) == (number == 5)
            assert ("feedback.md" in text) == (number > 1)
    assert "- too many" in field.prompt("team-01", 2, 20, ["too many"])


def test_both_reviews_run_before_grading(tmp_path):
    for name in field.FILES:
        shutil.copyfile(field.KIT / "templates" / name, tmp_path / name)
    assert field.problems_in(tmp_path, "team-01", STORE) == []
    assert "family" in " ".join(field.problems_in(tmp_path, "team-02", STORE))
    source = (tmp_path / "strategy.py").read_text()
    # an ordinary word that is also a coin is fine, a coin's name is not
    (tmp_path / "strategy.py").write_text(source + '\nkind = "band"\n')
    assert field.problems_in(tmp_path, "team-01", STORE) == []
    (tmp_path / "strategy.py").write_text(source + '\nkind = "DOGE"\n')
    assert "coin name" in " ".join(field.problems_in(tmp_path, "team-01", STORE))
    # only the strict review knows this way to read a file
    (tmp_path / "strategy.py").write_text(source + '\nx = pd.read_parquet("a")\n')
    assert field.problems_in(tmp_path, "team-01", STORE)


@pytest.mark.parametrize(
    ("measured", "choice", "entered"),
    [
        ({1: True, 2: True, 3: True}, {"round": 2}, 2),
        ({1: True, 2: True, 3: True}, None, 3),
        ({1: True, 2: True, 3: False}, {"round": 3}, 2),  # its choice was not valid
        ({1: True, 2: False}, {"round": 9}, 1),
        ({1: True}, "2", 1),
        ({1: False}, {"round": 1}, None),
    ],
)
def test_a_team_enters_its_choice_or_its_last_valid_book(measured, choice, entered):
    assert field.final_round(measured, choice) == entered


def test_a_dead_gateway_costs_no_round(tmp_path, monkeypatch):
    monkeypatch.setattr(field, "STATE", tmp_path / "state")
    monkeypatch.setattr(field, "STAGE", tmp_path / "stage")
    monkeypatch.setattr(field.time, "sleep", lambda seconds: None)
    calls = []

    def dead(stage, *, log, **options):
        calls.append(options["seconds"])
        log.write_text("connection refused")
        return 1, 5.0, []

    monkeypatch.setattr(field.v65_jail, "run_agent", dead)
    runner = field.Field.__new__(field.Field)
    runner.name, runner.seconds, runner.rounds = "field", 5400, 5
    runner.mount, runner.store, runner.design = tmp_path, STORE, d.load()
    with pytest.raises(field.RoundInterruptedError):
        runner.research("team-01", 1, tmp_path)
    assert calls == [5400] * 3  # each new try has the full time
    assert runner.results("team-01") == []


def test_the_result_of_a_round_is_stored_as_json(tmp_path, monkeypatch):
    """A team whose files stay broken keeps its place: the round is recorded, not graded."""

    monkeypatch.setattr(field, "STATE", tmp_path / "state")
    monkeypatch.setattr(field, "STAGE", tmp_path / "stage")
    (tmp_path / "stage/field/team-01/lane").mkdir(parents=True)
    runner = field.Field.__new__(field.Field)
    runner.name, runner.rounds, runner.kit = "field", 5, "kit"
    monkeypatch.setattr(runner, "research", lambda *a: (["missing strategy.py"], 3))
    result = runner.play("team-01", 1, tmp_path)
    assert not result["valid"] and runner.results("team-01") == [json.loads(json.dumps(result))]
    lane = tmp_path / "stage/field/team-01/lane"
    assert "missing strategy.py" in (lane / "feedback.md").read_text()
