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


@pytest.fixture
def played(tmp_path, monkeypatch):
    """Runs one round in which each session does what ``sessions`` says; returns their seconds."""

    monkeypatch.setattr(field, "STATE", tmp_path / "state")
    monkeypatch.setattr(field, "STAGE", tmp_path / "stage")
    monkeypatch.setattr(field.time, "sleep", lambda seconds: None)
    runner = field.Field.__new__(field.Field)
    runner.name, runner.seconds, runner.rounds = "field", 5400, 5
    runner.mount, runner.store, runner.design = tmp_path, STORE, d.load()

    def play(*sessions):
        given = []

        def session(stage, *, log, seconds, **options):
            code, spent, says, writes = sessions[len(given)]
            given.append(seconds)
            log.write_text(says)
            if writes:
                for name in field.FILES:
                    shutil.copyfile(field.KIT / "templates" / name, stage / "lane" / name)
                (stage / "lane/configuration.json").write_text(writes)
            return code, spent, []

        monkeypatch.setattr(field.v65_jail, "run_agent", session)
        return given, lambda: runner.research("team-01", 1, tmp_path)

    return play


GOOD = (field.KIT / "templates/configuration.json").read_text()


def test_a_dead_service_costs_no_round(played):
    dead = (1, 5.0, "connection refused", None), (1, 2000.0, "connection refused", None)
    given, research = played(*dead, dead[0])
    with pytest.raises(field.RoundInterruptedError):
        research()
    assert given == [5400] * 3  # nothing was written, so each new session has the full time


def test_a_session_that_dies_halfway_gets_its_time_back(played):
    given, research = played((1, 2000.0, "reset", GOOD), (0, 3000.0, "done", None))
    assert research() == ([], 1) and given == [5400, 3400]


def test_a_quota_stop_waits_and_goes_on(played):
    quota = (1, 5300.0, "429 quota exceeded, resets in 10m", GOOD)
    given, research = played(quota, (124, 1200.0, "", None))
    assert research() == ([], 1) and given == [5400, field.REPAIR_SECONDS]


def test_broken_files_get_two_repairs(played):
    given, research = played(*[(0, 100.0, "", "{")] * 3)
    problems, attempts = research()
    assert problems and attempts == 3 and given == [5400] + [field.REPAIR_SECONDS] * 2


def test_a_link_never_reaches_a_file_outside_the_lane(tmp_path, monkeypatch):
    monkeypatch.setattr(field, "STATE", tmp_path / "state")
    monkeypatch.setattr(field, "STAGE", tmp_path / "stage")
    lane = tmp_path / "stage/field/team-01/lane"
    lane.mkdir(parents=True)
    outside = tmp_path / "secret"
    outside.write_text("mine")
    for name in ("NOTES.md", "feedback.md"):
        (lane / name).symlink_to(outside)
    assert "NOTES.md must be a real file" in field.problems_in(lane, "team-01", STORE)[0]
    runner = field.Field.__new__(field.Field)
    runner.name, runner.rounds, runner.kit = "field", 5, "kit"
    monkeypatch.setattr(runner, "research", lambda *a: (["a link"], 3))
    runner.play("team-01", 1, tmp_path)
    assert outside.read_text() == "mine"
    assert not (tmp_path / "state/field/team-01/r1/NOTES.md").exists()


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


@pytest.mark.skipif(not (field.STAGE / "training").exists(), reason="needs the teams' data")
def test_teams_get_the_copy_that_ends_with_the_visible_period():
    runner = field.Field(False, 5400, 5)
    end = json.loads((runner.mount / "manifest.json").read_text())["end"]
    assert end[:10] == d.load()["calendar"]["visible"]["end"][:10] == "2024-12-16"
