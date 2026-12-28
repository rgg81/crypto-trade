"""The field runner's decisions: what a team is told, what is refused, which book is entered."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v67 import design as d
from crypto_trade.tournament.v67 import feedback, verdict

sys.path.insert(0, str(d.ROOT / "tools"))
import run_v67_field as field  # noqa: E402

SYMBOLS = frozenset({"BTCUSDT", "DOGEUSDT", "BANDUSDT"})
IDEA = dict(title="Tired sellers", measures="volume after falls", why="they must", fails_if="no")
# What no team may read: earlier or numbered editions, hidden dates, other names of this project.
LEAKS = (
    r"(?i)\bv\d\d\b|top-?40|edition|tourn|202[56]|2024-(?:0[7-9]|1)|holdout|catch-?up|team-\d|t62"
)


def test_no_text_for_a_team_says_anything_about_editions_or_hidden_dates():
    texts = [field.draft_prompt([], 10), field.draft_prompt([IDEA], 10)]
    texts += [field.prompt(IDEA, n, 90, stopped=s) for n in (1, 2, 3) for s in (False, True)]
    texts.append(field.prompt(IDEA, 2, 20, ["too many"]))
    texts.append((field.v67_jail.STAGE / "kit/py").read_text())
    texts += [p.read_text() for p in field.KIT.rglob("*") if p.suffix in (".py", ".md", ".json")]
    texts.append(field.v63.team_config_text(5400))
    assert not [found for text in texts for found in re.findall(LEAKS, text)]
    assert str(field.STAGE) == str(field.v63.STAGE_ROOT) and not re.search(LEAKS, str(field.STAGE))


def test_each_prompt_holds_the_idea_and_what_belongs_to_its_round():
    for number in (1, 2, 3):
        text = field.prompt(IDEA, number, 90)
        assert all(value in text for value in IDEA.values()) and "90 minutes" in text
        assert ("final.json" in text) == (number == 3)
        assert ("feedback.md" in text) == (number > 1) == ("replace the idea" not in text)
    assert "- too many" in field.prompt(IDEA, 2, 20, ["too many"])
    assert "stopped your last session" in field.prompt(IDEA, 1, 60, stopped=True)
    assert "1. **Tired sellers**: volume after falls" in field.draft_prompt([IDEA], 10)


def test_the_order_of_the_draft_is_fixed_and_complete():
    order = field.draft_order(field.TEAMS)
    assert order == field.draft_order(field.TEAMS) != field.TEAMS and sorted(order) == field.TEAMS
    assert field.draft_order(["team-01", "team-02"]) == [t for t in order if t[-2:] in ("01", "02")]


@pytest.mark.parametrize("text", ["{", "[]", '{"title": "x"}', json.dumps(IDEA | {"why": " "})])
def test_an_incomplete_idea_is_none(tmp_path, text):
    path = tmp_path / "idea.json"
    assert field.read_idea(path) is None
    path.write_text(text)
    assert field.read_idea(path) is None
    path.write_text(json.dumps(IDEA | {"why": "they\n\nmust", "extra": 1}))
    assert field.read_idea(path) == IDEA


def test_the_later_team_must_move_away():
    rng = np.random.default_rng(1)
    a, b, c = (pd.Series(rng.normal(size=500)) for _ in range(3))
    own = {"team-01": a, "team-02": a + 0.5 * b, "team-03": c, "team-04": a - 0.1 * c}
    found = field.closest(own, ["team-02", "team-03", "team-04", "team-01"], 0.5)
    assert set(found) == {"team-04", "team-01"}
    assert found["team-01"][0] == "team-04" and found["team-01"][1] > 0.9
    assert field.closest({"team-01": a}, ["team-02", "team-01"], 0.5) == {}


def test_both_reviews_run_before_grading(tmp_path):
    for name in field.FILES:
        shutil.copyfile(field.KIT / "templates" / name, tmp_path / name)
    assert field.problems_in(tmp_path, SYMBOLS) == []
    source = (tmp_path / "strategy.py").read_text()
    # an ordinary word that is also a coin is fine, a coin's name is not
    (tmp_path / "strategy.py").write_text(source + '\nkind = "band"\n')
    assert field.problems_in(tmp_path, SYMBOLS) == []
    (tmp_path / "strategy.py").write_text(source + '\nkind = "DOGE"\n')
    assert "coin name" in " ".join(field.problems_in(tmp_path, SYMBOLS))
    # only the strict review knows this way to read a file
    (tmp_path / "strategy.py").write_text(source + '\nx = pd.read_parquet("a")\n')
    assert field.problems_in(tmp_path, SYMBOLS)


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
def runner(tmp_path, monkeypatch):
    monkeypatch.setattr(field, "STATE", tmp_path / "state")
    monkeypatch.setattr(field, "STAGE", tmp_path / "stage")
    monkeypatch.setattr(field.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(field.v63, "ensure_team_hermes_home", lambda *_: tmp_path)
    monkeypatch.setattr(field.v63, "host_alibaba_key", lambda: "")
    found = field.Field.__new__(field.Field)
    found.name, found.seconds, found.rounds, found.kit = "field", 5400, 3, "kit"
    found.design, found.symbols, found.seen = d.load(), SYMBOLS, tmp_path
    found.order = ["team-02", "team-01"]
    for team in found.order:
        found.lane(team).mkdir(parents=True)
    return found


@pytest.fixture
def played(runner, monkeypatch):
    """Runs one round in which each session does what ``sessions`` says; returns their seconds."""

    for team in runner.order:
        runner.keep_idea(team, IDEA | {"title": f"Idea of {team}"})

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

        monkeypatch.setattr(field.v67_jail, "run_agent", session)
        return given, lambda: runner.research("team-01", 1)

    return play


GOOD = (field.KIT / "templates/configuration.json").read_text()


def test_the_draft_goes_in_order_and_each_team_sees_the_ideas_before(runner, monkeypatch):
    seen = []

    def session(stage, *, prompt, log, **options):
        seen.append((stage.name, prompt))
        if len(seen) > 1:  # the first team needs a second try
            idea = IDEA | {"title": f"Number {len(seen)}"}
            (stage / "lane/idea.json").write_text(json.dumps(idea))
        return 0, 100.0, []

    monkeypatch.setattr(field.v67_jail, "run_agent", session)
    runner.draft()
    assert [team for team, _ in seen] == ["team-02", "team-02", "team-01"]
    assert "you choose first" in seen[1][1] and "1. **Number 2**" in seen[2][1]
    assert [runner.ideas()[t]["title"] for t in runner.order] == ["Number 2", "Number 3"]
    runner.draft()  # resumed: nothing is asked again
    assert len(seen) == 3


def test_a_team_reads_the_ideas_that_are_taken_but_not_whose(played, runner):
    _, research = played((0, 3000.0, "done", GOOD))
    assert research() == ([], 1)
    taken = (runner.lane("team-01") / "taken.md").read_text()
    assert "Idea of team-02" in taken and "Idea of team-01" not in taken


def test_a_dead_service_costs_no_round(played):
    dead = (1, 5.0, "connection refused", None), (1, 2000.0, "connection refused", None)
    given, research = played(*dead, dead[0])
    with pytest.raises(field.RoundInterruptedError):
        research()
    assert given == [5400] * 3  # nothing was written, so each new session has the full time


def test_a_session_that_dies_halfway_gets_its_time_back(played):
    given, research = played((1, 2000.0, "reset", GOOD), (0, 3000.0, "done", None))
    assert research() == ([], 1) and given == [5400, 3400]


def test_a_round_stopped_from_outside_goes_on_with_the_time_left(played, runner):
    given, research = played((0, 3000.0, "done", GOOD))
    log = runner.record("team-01", 1) / "session.log"
    log.parent.mkdir(parents=True)
    header = "\n=== {} model auto, cpu 0, {} s ===\n{{}}\n"
    log.write_text(
        header.format("2026-12-27T10:00:00Z", 5400) + header.format("2026-12-27T12:00:00Z", 4000)
    )
    stopped = pd.Timestamp("2026-12-27T12:10:00Z").timestamp()
    os.utime(log, (stopped, stopped))
    assert research() == ([], 1) and given == [3400]


def test_a_quota_stop_waits_and_goes_on(played):
    quota = (1, 5300.0, "429 quota exceeded, resets in 10m", GOOD)
    given, research = played(quota, (124, 1200.0, "", None))
    assert research() == ([], 1) and given == [5400, field.REPAIR_SECONDS]


def test_broken_files_get_two_repairs(played):
    given, research = played(*[(0, 100.0, "", "{")] * 3)
    problems, attempts = research()
    assert problems and attempts == 3 and given == [5400] + [field.REPAIR_SECONDS] * 2


def test_grading_waits_for_free_memory(monkeypatch):
    assert field.free_gb() > 0
    free, waited = iter([3.0, 7.9, 8.1]), []
    monkeypatch.setattr(field, "free_gb", lambda: next(free))
    monkeypatch.setattr(field.time, "sleep", waited.append)
    field.wait_for_memory()
    assert len(waited) == 2


def test_a_teams_program_gets_two_gigabytes_and_is_killed_first(tmp_path):
    folders = {"kit": tmp_path, "data": tmp_path, "home": tmp_path}
    argv = field.v67_jail.v65_jail.jail(tmp_path, command=["true"], **folders)
    before = argv[: argv.index("bwrap")]
    script = "import resource as r; print(open('/proc/self/oom_score_adj').read(), end='');"
    script += "print(r.getrlimit(r.RLIMIT_DATA)[1]); bytearray(3 << 30)"
    ran = subprocess.run([*before, sys.executable, "-c", script], capture_output=True, text=True)
    assert ran.stdout.split() == ["1000", str(2 << 30)] and "MemoryError" in ran.stderr


def measured(number, market):
    """A result as ``Field.grade`` writes it, from made-up returns on made-up averages."""

    markets = {}
    for name, average in market.items():
        daily = average * 0 + np.random.default_rng(number).normal(0.0002, 0.003, len(average))
        markets[name] = dict(
            daily=daily.tolist(), unique=0.5, failed=[], volatility=0.05, halted=False, errors=[],
            invalid_weeks=0, beta=0.1, sharpe=0.4, drawdown=0.1, turnover=9.0, costs=0.01, net=0.2,
            largest_coin=0.1, breadth=20.0,
            quarters=[dict(start="2022-01-03", condition="flat", coins=0.01, book=0.01)],
        )  # fmt: skip
    kinds = dict.fromkeys(verdict.KINDS, 0.3)
    return {"valid": True, "score": 0.3, "by_kind": kinds, "failed": [], "markets": markets}


def test_after_a_round_every_team_gets_feedback_and_twins_are_told(runner, monkeypatch, tmp_path):
    days = pd.date_range("2022-01-03", periods=182, tz="UTC")
    rng = np.random.default_rng(1)
    runner.averages = {m: pd.Series(rng.normal(0, 0.03, 182), days) for m in d.VISIBLE}
    books = {
        n: measured(k + 9, runner.averages) for k, n in enumerate(field.REFERENCES + field.SHARED)
    }
    monkeypatch.setattr(runner, "references", lambda: books)
    for team in runner.order:
        runner.keep_idea(team, IDEA | {"title": f"Idea of {team}"})
        folder = runner.record(team, 1)
        folder.mkdir(parents=True)
        result = {"team": team, "round": 1, "problems": []} | measured(1, runner.averages)
        (folder / "result.json").write_text(json.dumps(result))
        (folder / "idea.json").write_text(json.dumps(runner.ideas()[team]))
    (runner.record("team-01", 1) / "idea.json").write_text(json.dumps(IDEA | {"title": "New"}))
    outside = tmp_path / "secret"
    outside.write_text("mine")
    (runner.lane("team-01") / "feedback.md").symlink_to(outside)
    runner.close(1)
    assert outside.read_text() == "mine" and runner.ideas()["team-01"]["title"] == "New"
    first, later = ((runner.lane(t) / "feedback.md").read_text() for t in runner.order)
    assert "moves like" not in first and '"Idea of team-02"' in later
    assert "correlation 1.00" in later and not re.search(
        LEAKS, first + later.replace("team-02", "")
    )
    assert "| momentum |" in first and "random" not in first


def test_what_all_books_with_stops_share_is_no_overlap():
    days = pd.date_range("2022-01-03", periods=182, tz="UTC")
    rng = np.random.default_rng(1)
    averages = {m: pd.Series(rng.normal(0, 0.03, 182), days) for m in d.VISIBLE}
    stops = rng.normal(0, 0.005, 182)

    def book(own):
        return {"markets": {m: {"daily": (own + stops).tolist()} for m in d.VISIBLE}}

    chance = [book(rng.normal(0, 0.003, 182)) for _ in range(10)]
    shared, none = feedback.shared_part(chance[2:], averages), {m: averages[m] for m in d.VISIBLE}
    before = [feedback.own_returns(b, averages, none) for b in chance[:2]]
    after = [feedback.own_returns(b, averages, shared) for b in chance[:2]]
    assert before[0].corr(before[1]) > 0.6 and abs(after[0].corr(after[1])) < 0.25
    assert len(after[0]) == 364


def test_broken_files_and_links_are_recorded_and_never_followed(runner, monkeypatch, tmp_path):
    outside = tmp_path / "secret"
    outside.write_text("mine")
    (runner.lane("team-01") / "NOTES.md").symlink_to(outside)
    assert "must be a real file" in field.problems_in(runner.lane("team-01"), SYMBOLS)[0]
    for team in runner.order:
        runner.keep_idea(team, IDEA)
    monkeypatch.setattr(runner, "research", lambda *a: (["missing strategy.py"], 3))
    monkeypatch.setattr(
        runner, "references", lambda: dict.fromkeys(field.REFERENCES + field.SHARED)
    )
    runner.averages = {}
    for team in runner.order:
        runner.play(team, 1)
    runner.close(1)
    assert not runner.result("team-01", 1)["valid"]
    assert not (runner.record("team-01", 1) / "NOTES.md").exists()
    assert "missing strategy.py" in (runner.lane("team-01") / "feedback.md").read_text()
