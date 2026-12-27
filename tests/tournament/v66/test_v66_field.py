"""The field runner's decisions: what a team is told, what is refused, which book is entered."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v66 import design as d
from crypto_trade.tournament.v66.data import hidden

sys.path.insert(0, str(d.ROOT / "tools"))
import run_v66_field as field  # noqa: E402


def design_days(period):
    start, end = d.interval(period)
    return pd.date_range(start, end, freq="D", inclusive="left")


STORE = SimpleNamespace(symbols=["BTCUSDT", "DOGEUSDT", "BANDUSDT"])


def test_every_team_gets_its_own_idea_and_no_hidden_information():
    assert len(field.TEAMS) == d.load()["field"]["teams"]
    assert sorted(field.IDEA.values()) == sorted(field.IDEAS)
    for team in field.TEAMS:
        for number in range(1, 4):
            text = field.prompt(team, number, 90)
            assert f"--idea {field.IDEA[team]}" in text and "90 minutes" in text
            assert not re.search(r"\bV\d\d\b|20[12]\d|(?i:holdout|catchup|\bspot\b)|team-\d", text)
            assert ("final.json" in text) == (number == 3)
            shown = [name for name, idea in field.IDEAS.items() if idea in text]
            assert shown == [field.IDEA[team]]
            assert ("feedback.md" in text) == (number > 1)
    assert "- too many" in field.prompt("team-01", 2, 20, ["too many"])


def test_both_reviews_run_before_grading(tmp_path):
    for name in field.FILES:
        shutil.copyfile(field.KIT / "templates" / name, tmp_path / name)
    assert field.problems_in(tmp_path, "team-01", STORE) == []
    assert "idea" in " ".join(field.problems_in(tmp_path, "team-02", STORE))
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
    runner.name, runner.seconds, runner.rounds = "field", 5400, 3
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

        monkeypatch.setattr(field.v66_jail, "run_agent", session)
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


def test_a_round_stopped_from_outside_goes_on_with_the_time_left(played, tmp_path):
    given, research = played((0, 3000.0, "done", GOOD))
    log = tmp_path / "state/field/team-01/r1/session.log"
    log.parent.mkdir(parents=True)
    header = "\n=== {} model auto, cpu 0, {} s ===\n{{}}\n"
    log.write_text(
        header.format("2026-12-27T10:00:00Z", 5400) + header.format("2026-12-27T12:00:00Z", 4000)
    )
    stopped = pd.Timestamp("2026-12-27T12:10:00Z").timestamp()
    os.utime(log, (stopped, stopped))
    assert research() == ([], 1) and given == [3400]


def test_a_team_that_was_stopped_is_told_so():
    assert "Your folder is empty" in field.prompt("team-01", 1, 90)
    told = field.prompt("team-01", 1, 60, stopped=True)
    assert "Your folder is empty" not in told and "stopped your last session" in told


def test_teams_hear_nothing_about_earlier_editions():
    texts = [field.prompt(t, n, 90, stopped=s) for t in field.TEAMS for n in (1, 3) for s in (0, 1)]
    texts += [path.read_text() for path in (field.KIT / "docs").glob("*")]
    assert not [w for t in texts for w in re.findall(r"(?i)\bv\d\d\b|earlier tourn|trend book", t)]


def test_grading_waits_for_free_memory(monkeypatch):
    assert field.free_gb() > 0
    free, waited = iter([3.0, 7.9, 8.1]), []
    monkeypatch.setattr(field, "free_gb", lambda: next(free))
    monkeypatch.setattr(field.time, "sleep", waited.append)
    field.wait_for_memory()
    assert len(waited) == 2


def test_a_teams_program_gets_two_gigabytes_and_is_killed_first(tmp_path):
    folders = {"kit": tmp_path, "data": tmp_path, "home": tmp_path}
    argv = field.v66_jail.v65_jail.jail(tmp_path, command=["true"], **folders)
    before = argv[: argv.index("bwrap")]
    script = "import resource as r; print(open('/proc/self/oom_score_adj').read(), end='');"
    script += "print(r.getrlimit(r.RLIMIT_DATA)[1]); bytearray(3 << 30)"
    ran = subprocess.run([*before, sys.executable, "-c", script], capture_output=True, text=True)
    assert ran.stdout.split() == ["1000", str(2 << 30)] and "MemoryError" in ran.stderr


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
    runner.name, runner.rounds, runner.kit = "field", 3, "kit"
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
    runner.name, runner.rounds, runner.kit = "field", 3, "kit"
    monkeypatch.setattr(runner, "research", lambda *a: (["missing strategy.py"], 3))
    result = runner.play("team-01", 1, tmp_path)
    assert not result["valid"] and runner.results("team-01") == [json.loads(json.dumps(result))]
    lane = tmp_path / "stage/field/team-01/lane"
    assert "missing strategy.py" in (lane / "feedback.md").read_text()


@pytest.mark.skipif(not (field.STAGE / "training").exists(), reason="needs the teams' data")
def test_teams_get_the_copy_of_the_visible_coins_and_the_market():
    runner = field.Field(False, 5400, 3)
    end = json.loads((runner.mount / "manifest.json").read_text())["end"]
    assert end[:10] == d.load()["calendar"]["visible"]["end"][:10] == "2026-12-21"
    days = design_days(d.load()["calendar"]["visible"])
    assert runner.common.index.equals(days) and list(runner.common) == ["market"]
    assert not any(map(hidden, CausalStore.open(runner.mount, kind="mount").symbols))
