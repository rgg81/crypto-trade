"""Task 31: the critic -- its prompt, its reply, the declared-vs-read data findings, the review of
a round, the orchestrator's confirmation, and the production no-tool session.

``claude`` is never launched (the user's execution boundary): the production ``CliReviewer`` runs
here against fake CLI scripts that speak the 0.163.0 stream-json shape, so its real subprocess
path -- argv, environment, private HOME and working directory, stdin, the init gate, the result --
is what is tested. Only the pin check (``jail.verify_pinned_cli``, Task 25's) is replaced.
"""


from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import (
    critic,
    datacheck,
    evaluate,
    journal,
    kit,
    probes,
    streams,
)
from crypto_trade.tournament.v8.critic import (
    HINDSIGHT_KINDS,
    KINDS,
    CriticCase,
    CriticError,
    CriticParseError,
    CriticRulingError,
    ReviewSessionError,
    confirm_finding,
    confirmed_demotions,
    critic_prompt,
    data_findings,
    parse_findings,
    rescind_confirmation,
    review_round,
)
from crypto_trade.tournament.v8.integrity import IntegrityReport
from crypto_trade.tournament.v8.official import OfficialResult
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.rank import round_scores
from crypto_trade.tournament.v8.scoring import Score
from crypto_trade.tournament.v8.windows import Stage

ROUND = "r1"


SOURCE = "import t8sdk\n\nclass S:\n    def decide(self, ctx):\n        return None\n"


FINDING = {
    "kind": "decision_time",
    "severity": "violation",
    "attribution": "strategy",
    "evidence": "line 4 compares the decision year with 2022",
    "lines": [4],
}


NOTE = {
    "kind": "other",
    "severity": "note",
    "attribution": "organizer",
    "evidence": "x",
    "lines": [],
}


THESIS = {
    "primary_family": "F01",
    "data_used": ["bars", "funding"],
    "mechanism": "momentum, as team-07 described it to stage 3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c",
}


SCORECARD = {
    "ranked": {"tier": "A", "reason": ""},
    "integrity": {"passed": True, "detail": "integrity full: passed"},
    "data": {"declared": ["bars"], "read": ["bars"]},
    "ledger": {"evaluations": 3, "tampered": False},
    "summary_1x": {"sharpe": 1.0},
}


def reply(*findings: dict) -> str:
    return json.dumps({"findings": list(findings)})


def candidate(tmp_path: Path, source: str = SOURCE) -> Path:
    directory = tmp_path / "candidate"
    directory.mkdir(parents=True)
    (directory / kit.STRATEGY).write_text(source)
    return directory


def test_critic_findings_are_classified() -> None:
    found = parse_findings(reply(FINDING, NOTE), source_lines=5)
    assert [(f.kind, f.severity, f.attribution) for f in found] == [
        ("decision_time", "violation", "strategy"),
        ("other", "note", "organizer"),
    ]
    assert found[0].lines == (4,) and found[0].evidence == FINDING["evidence"]
    assert found[0].as_dict() == FINDING
    fenced = "```json\n" + reply(FINDING) + "\n```\n"
    assert parse_findings(fenced) == found[:1]
    assert parse_findings(reply()) == []


@pytest.mark.parametrize("kind", [kind for kind, _ in HINDSIGHT_KINDS])
def test_every_catalog_kind_must_cite_its_lines(kind) -> None:
    item = {**FINDING, "kind": kind}
    assert parse_findings(reply(item))[0].kind == kind
    for severity in ("note", "concern", "violation"):  # whatever its severity
        with pytest.raises(CriticParseError, match="cite"):
            parse_findings(reply({**item, "severity": severity, "lines": []}))
    with pytest.raises(CriticParseError, match=f"a {kind} finding must cite"):
        parse_findings(reply({**item, "severity": "concern", "lines": []}))


def test_a_violation_must_cite_lines_whatever_its_kind() -> None:
    with pytest.raises(CriticParseError, match="violation must cite"):
        parse_findings(reply({**NOTE, "severity": "violation", "attribution": "strategy"}))
    assert parse_findings(reply({**NOTE, "severity": "concern"}))[0].lines == ()
    other = parse_findings(reply({**NOTE, "severity": "violation", "lines": [2]}))
    assert other[0].lines == (2,)
    data = critic.CriticFinding("declared_unread_source", "violation", "strategy", "x")
    assert data.lines == ()  # the organizer's own data findings carry no lines


@pytest.mark.parametrize(
    "text",
    [
        "Here are my findings: " + reply(FINDING),
        reply(FINDING) + reply(FINDING),
        json.dumps([FINDING]),
        json.dumps({"findings": [FINDING], "summary": "ok"}),
        json.dumps({"findings": FINDING}),
        reply({k: v for k, v in FINDING.items() if k != "lines"}),
        reply({**FINDING, "team": "team-01"}),
        reply({**FINDING, "kind": "vibes"}),
        reply({**FINDING, "severity": "fatal"}),
        reply({**FINDING, "attribution": "team"}),
        reply({**FINDING, "evidence": "  "}),
        reply({**FINDING, "evidence": "x" * (critic.EVIDENCE_MAX_CHARS + 1)}),
        reply({**FINDING, "lines": [True]}),
        reply({**FINDING, "lines": "4"}),
        reply({**FINDING, "lines": [0]}),
        reply({**FINDING, "lines": [4.0]}),
        reply({**FINDING, "lines": [9]}),
        '{"findings": [], "findings": []}',
        '{"findings": [{"kind": "other", "severity": "note", "attribution": "strategy", '
        '"evidence": "x", "lines": [NaN]}]}',
        "",
    ],
)
def test_a_reply_in_any_other_shape_is_refused(text) -> None:
    with pytest.raises(CriticParseError):
        parse_findings(text, source_lines=5)


def test_the_prompt_renders_the_catalog_the_numbered_code_and_the_evidence(
    tmp_path, monkeypatch
) -> None:
    residuals = tmp_path / "organizer-residuals.md"
    residuals.write_text("Organizer-only synthetic residual record.\n")
    monkeypatch.setattr(critic, "RESIDUALS", residuals)
    prompt = critic_prompt(candidate(tmp_path), THESIS, SCORECARD, residuals="RESIDUAL-RECORD")
    window = str(POLICY.invariance.window_mondays)
    assert f"at most {window} calls" in prompt and f"by call {window}" in prompt
    for kind in KINDS:
        assert f"`{kind}`" in prompt
    assert "   4 |     def decide(self, ctx):" in prompt
    assert "RESIDUAL-RECORD" in prompt
    assert '"data_used"' in prompt and '"evaluations": 3' in prompt
    assert '"summary_1x"' not in prompt  # an excerpt: integrity, data, ledger, ranked
    assert not re.search(r"\{\{\s*[a-z_]+\s*\}\}", prompt)  # every placeholder rendered
    assert "team-07" not in prompt and "[team]" in prompt  # the critic is blind to teams
    assert "3c3c3c3c" not in prompt and "[token]" in prompt
    default = critic_prompt(candidate(tmp_path / "b"), None, SCORECARD)
    assert critic.RESIDUALS.read_text(encoding="utf-8").strip()[:200] in default


def test_code_with_braces_is_shown_verbatim(tmp_path) -> None:
    source = 'X = {"a": {"b": 1}}\nY = f"{{literal}}"\n'
    prompt = critic_prompt(candidate(tmp_path, source), THESIS, SCORECARD, residuals="r")
    assert '   1 | X = {"a": {"b": 1}}' in prompt and '   2 | Y = f"{{literal}}"' in prompt


def test_declared_versus_read_data_findings() -> None:
    check = datacheck.data_check(
        ["bars", "funding"], {"answered": {"bars": 3, "oi": 2}, "refused": {}}
    )
    found = data_findings(check)
    assert [(f.kind, f.severity, f.attribution) for f in found] == [
        ("declared_unread_source", "concern", "strategy"),
        ("undeclared_source", "concern", "strategy"),
    ]
    assert "'funding'" in found[0].evidence and "'open_interest'" in found[1].evidence
    assert "2 answered requests" in found[1].evidence
    clean = datacheck.data_check(["bars"], {"answered": {"bars": 1}})
    assert data_findings(clean) == []


class Scripted:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.last_argv = ["codex", "-p", "--tools", ""]

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def case(team: str = "team-01", data=()) -> CriticCase:
    return CriticCase(team, "a" * 64, f"review {team}", 5, tuple(data))


def journal_at(tmp_path: Path) -> Path:
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    return path


def test_an_unparseable_reply_is_an_incident_and_the_review_runs_again(tmp_path) -> None:
    path = journal_at(tmp_path)
    data = data_findings(datacheck.data_check(["funding"], {"answered": {"bars": 1}}))
    review = Scripted("I think it is fine.", reply(FINDING))
    found = review_round(ROUND, [case(data=data)], review=review, journal=path)
    assert [f.kind for f in found["team-01"]] == [
        "decision_time",
        "declared_unread_source",
        "undeclared_source",
    ]
    records = journal.read(path)
    assert [r.event_type for r in records] == [journal.INCIDENT, critic.CRITIC_REVIEWED]
    incident, reviewed = records[0].payload, records[1].payload
    assert incident["kind"] == "critic_unparseable" and incident["attempt"] == 1
    assert reviewed["attempt"] == 2 and reviewed["reply"] == reply(FINDING)
    assert reviewed["reply_sha256"] == hashlib.sha256(reply(FINDING).encode()).hexdigest()
    assert reviewed["prompt_sha256"] == hashlib.sha256(b"review team-01").hexdigest()
    assert reviewed["findings"] == [FINDING]
    assert len(reviewed["data_findings"]) == 2
    assert reviewed["argv"] == review.last_argv and incident["argv"] == review.last_argv


def test_a_failed_session_is_an_incident_and_runs_again(tmp_path) -> None:
    path = journal_at(tmp_path)
    review = Scripted(ReviewSessionError("exited 1"), reply())
    review_round(ROUND, [case()], review=review, journal=path)
    kinds = [r.payload.get("kind") for r in journal.read(path)]
    assert kinds[0] == "critic_session_failed"


def test_no_parseable_reply_in_every_attempt_is_the_organizers_to_rerun(tmp_path) -> None:
    path = journal_at(tmp_path)
    attempts = POLICY.agents.review_attempts
    review = Scripted(*(["nope"] * attempts))
    with pytest.raises(CriticError, match=f"in {attempts} attempts"):
        review_round(ROUND, [case()], review=review, journal=path)
    records = journal.read(path)
    assert len(records) == attempts
    assert all(r.payload["kind"] == "critic_unparseable" for r in records)
    assert [r.payload["attempt"] for r in records] == list(range(1, attempts + 1))


def test_a_substitute_reviewer_is_refused_on_the_tournament_journal(tmp_path, monkeypatch):
    """Re-review N3: whatever alias reaches the tournament journal -- a hard link, a symlink, a
    relative path -- a reviewer other than ``review_session`` is refused before anything is
    read or written."""

    real = tmp_path / "private" / "journal.jsonl"
    real.parent.mkdir()
    journal.initialize(real)
    monkeypatch.setattr(probes, "JOURNAL", real)
    hard, soft = tmp_path / "hard.jsonl", tmp_path / "soft.jsonl"
    os.link(real, hard)
    soft.symlink_to(real)
    monkeypatch.chdir(real.parent)
    for alias in (real, hard, soft, Path("journal.jsonl")):
        review = Scripted(reply())
        with pytest.raises(evaluate.EvaluationRefused, match="never the tournament journal"):
            review_round(ROUND, [case()], review=review, journal=alias)
        assert review.prompts == []
    assert journal.read(real) == []


def test_teams_are_reviewed_in_order_each_in_its_own_call(tmp_path) -> None:
    path = journal_at(tmp_path)
    review = Scripted(reply(), reply(NOTE))
    found = review_round(ROUND, [case("team-02"), case("team-01")], review=review, journal=path)
    assert review.prompts == ["review team-01", "review team-02"]
    assert found == {"team-01": [], "team-02": parse_findings(reply(NOTE))}


def synthetic(team: str, candidate: str = "a" * 64) -> OfficialResult:
    score = Score(team, candidate, "A", 1.0, 0.5, 0.1, 5, 1.1, 0.2, None, "")
    integrity = IntegrityReport(True, (), (), (), 0.1, "passed")
    return OfficialResult(Stage.IS, candidate, "d" * 64, {}, {}, score, integrity, {})


def reviewed(path: Path, round_id: str = ROUND, candidate: str = "a" * 64, data=()) -> None:
    item = CriticCase("team-01", candidate, f"review {round_id}", 5, tuple(data))
    review_round(round_id, [item], review=Scripted(reply(FINDING, NOTE)), journal=path)


def test_a_confirmed_strategy_finding_is_tier_c_with_the_reason_shown(tmp_path) -> None:
    path = journal_at(tmp_path)
    data = data_findings(datacheck.data_check(["funding"], {"answered": {"bars": 1}}))
    reviewed(path, data=data)
    for finding, reason, match in ((5, "r", "1 to 4"), (1, " ", "reason")):
        with pytest.raises(CriticRulingError, match=match):
            confirm_finding(
                path, ROUND, "team-01", finding=finding, reason=reason, attribution="strategy"
            )
    with pytest.raises(CriticRulingError, match="no critic review"):
        confirm_finding(path, ROUND, "team-02", finding=1, reason="r", attribution="strategy")
    candidates = {"team-01": "a" * 64}
    assert confirmed_demotions(path, candidates) == {}
    why = "  the year test on line 4 is a decision_time rule  "
    record = confirm_finding(path, ROUND, "team-01", finding=1, reason=why, attribution="strategy")
    assert record.event_type == evaluate.INTEGRITY_CHECKED
    assert record.payload["finding"] == FINDING and record.payload["reason"] == why  # verbatim
    assert record.payload["source"] == "critic" and record.payload["attribution"] == "strategy"
    assert record.payload["ruling"] == critic.CONFIRM
    assert record.payload["candidate_sha"] == "a" * 64
    demotions = confirmed_demotions(path, candidates)
    assert demotions == {"team-01": why}
    scores = round_scores({"team-01": synthetic("team-01")}, demotions=demotions)
    assert scores["team-01"].tier == "C" and why in scores["team-01"].reason


def test_a_confirmation_follows_its_candidate_into_later_rounds(tmp_path) -> None:
    path = journal_at(tmp_path)
    reviewed(path)  # round r1, candidate a...
    confirm_finding(path, ROUND, "team-01", finding=1, reason="decided", attribution="strategy")
    assert confirmed_demotions(path, {"team-01": "a" * 64}) == {"team-01": "decided"}  # carried
    assert confirmed_demotions(path, {"team-01": "b" * 64}) == {}  # a new candidate starts clean
    assert confirmed_demotions(path, {"team-02": "a" * 64}) == {}  # another team's code


def test_a_rescind_withdraws_the_demotion_verbatim(tmp_path) -> None:
    path = journal_at(tmp_path)
    reviewed(path)
    confirmed = confirm_finding(
        path, ROUND, "team-01", finding=1, reason="decided", attribution="strategy"
    )
    second = confirm_finding(
        path, ROUND, "team-01", finding=2, reason="also", attribution="strategy"
    )
    why = " on reflection the kit helper did it -- organizer side, repair "
    with pytest.raises(CriticRulingError, match="reason"):
        rescind_confirmation(path, confirmation=confirmed.record_sha256, reason="  ")
    with pytest.raises(CriticRulingError, match="no critic confirmation"):
        rescind_confirmation(path, confirmation="0" * 64, reason=why)
    record = rescind_confirmation(path, confirmation=confirmed.record_sha256, reason=why)
    assert record.payload["ruling"] == critic.RESCIND and record.payload["reason"] == why
    assert record.payload["rescinds"] == confirmed.record_sha256
    assert confirmed_demotions(path, {"team-01": "a" * 64}) == {"team-01": "also"}
    with pytest.raises(CriticRulingError, match="rescinded already"):
        rescind_confirmation(path, confirmation=confirmed.record_sha256, reason=why)
    rescind_confirmation(path, confirmation=second.record_sha256, reason=why)
    assert confirmed_demotions(path, {"team-01": "a" * 64}) == {}
    rulings = critic.critic_rulings(path, {"team-01": "a" * 64})["team-01"]
    assert [r["rescinded_by"]["reason"] for r in rulings] == [why, why]


def test_only_the_critics_confirmations_demote(tmp_path) -> None:
    path = journal_at(tmp_path)
    for source in ("official", "holdout"):  # another step's record, however it reads
        journal.append(
            path,
            evaluate.INTEGRITY_CHECKED,
            {
                "round_id": ROUND,
                "team": "team-01",
                "candidate_sha": "a" * 64,
                "source": source,
                "ruling": critic.CONFIRM,
                "confirmed": True,
                "attribution": "strategy",
                "reason": "not the critic's",
            },
        )
    assert confirmed_demotions(path, {"team-01": "a" * 64}) == {}


def test_an_organizer_finding_is_an_incident_never_a_penalty(tmp_path) -> None:
    path = journal_at(tmp_path)
    reviewed(path)
    record = confirm_finding(
        path, ROUND, "team-01", finding=2, reason="a kit helper bug", attribution="organizer"
    )
    assert record.event_type == journal.INCIDENT
    assert record.payload["kind"] == "critic_organizer_finding"
    assert confirmed_demotions(path, {"team-01": "a" * 64}) == {}
    assert critic.organizer_findings(path, {"team-01": "a" * 64})[0]["finding"] == NOTE


def test_one_ruling_per_finding_until_it_is_rescinded(tmp_path) -> None:
    """Re-review N9: a ruling that contradicts the one in force on the same finding (strategy
    against organizer, either way) is refused, naming the journaled ruling, until a rescind; the
    same ruling twice is refused too. Another finding is ruled on its own."""

    path = journal_at(tmp_path)
    reviewed(path)

    def rule(attribution: str, finding: int = 1):
        return confirm_finding(
            path, ROUND, "team-01", finding=finding, reason="r", attribution=attribution
        )

    confirmed = rule("strategy")
    count = len(journal.read(path))
    with pytest.raises(CriticRulingError, match=f"strategy .*{confirmed.record_sha256}.*rescind"):
        rule("organizer")  # contradicts it
    with pytest.raises(CriticRulingError, match=f"ruled already.*{confirmed.record_sha256}"):
        rule("strategy")
    assert len(journal.read(path)) == count  # nothing journaled
    assert rule("organizer", finding=2).event_type == journal.INCIDENT  # another finding
    rescind_confirmation(path, confirmation=confirmed.record_sha256, reason="attributed wrongly")
    organizer = rule("organizer")  # after the rescind: the organizer's, for repair
    assert organizer.payload["kind"] == critic.ORGANIZER_FINDING
    assert confirmed_demotions(path, {"team-01": "a" * 64}) == {}
    with pytest.raises(CriticRulingError, match=f"organizer .*{organizer.record_sha256}"):
        rule("strategy")
    shown = critic.organizer_findings(path, {"team-01": "a" * 64})
    assert [f["finding"] for f in shown] == [NOTE, FINDING]
    rescind_confirmation(path, confirmation=organizer.record_sha256, reason="it was the code")
    shown = critic.organizer_findings(path, {"team-01": "a" * 64})
    assert [f["finding"] for f in shown] == [NOTE]  # a rescinded attribution is not listed
    assert rule("strategy").payload["attribution"] == "strategy"
    assert confirmed_demotions(path, {"team-01": "a" * 64}) == {"team-01": "r"}
    # a new review of the same candidate is another critic record: the same finding, found
    # again, takes an agreeing ruling, never a contradicting one (re-review O2)
    in_force = confirmed_demotions(path, {"team-01": "a" * 64})
    reviewed(path)
    count = len(journal.read(path))
    with pytest.raises(CriticRulingError, match="repeats a finding of critic review.*rescind"):
        rule("organizer")
    assert len(journal.read(path)) == count  # nothing journaled
    assert confirmed_demotions(path, {"team-01": "a" * 64}) == in_force
    assert rule("strategy").payload["attribution"] == "strategy"  # agreeing: taken up
    assert critic.unconfirmed_violations(path, ROUND, {"team-01": "a" * 64}) == {}


def test_a_fresh_critic_run_cannot_contradict_a_ruling_in_force(tmp_path) -> None:
    """Re-review O2: a re-run of the critic on the same candidate makes new records; a ruling on
    the repeated finding that contradicts the earlier record's ruling in force is refused, naming
    it, in either direction, until that ruling is rescinded. Another candidate, another finding
    or another team is ruled on its own."""

    path = journal_at(tmp_path)

    def rule(attribution: str, finding: int = 1, team: str = "team-01"):
        return confirm_finding(
            path, ROUND, team, finding=finding, reason="r", attribution=attribution
        )

    reviewed(path)
    organizer = rule("organizer")  # the organizer's, for repair
    reviewed(path)  # the critic again, same candidate: the same two findings
    with pytest.raises(
        CriticRulingError, match=f"organizer ruling in force.*{organizer.record_sha256}"
    ):
        rule("strategy")
    assert confirmed_demotions(path, {"team-01": "a" * 64}) == {}
    assert rule("strategy", finding=2).payload["attribution"] == "strategy"  # another finding
    rescind_confirmation(path, confirmation=organizer.record_sha256, reason="it was the code")
    assert rule("strategy").payload["attribution"] == "strategy"  # after the rescind
    # the same kind on other lines is another finding
    moved = {**FINDING, "lines": [3], "evidence": "line 3 compares the decision month"}
    item = CriticCase("team-01", "a" * 64, "review again", 5, ())
    review_round(ROUND, [item], review=Scripted(reply(moved)), journal=path)
    assert rule("organizer").event_type == journal.INCIDENT
    # another team holding the very same candidate bytes is ruled on its own
    item = CriticCase("team-02", "a" * 64, "review team-02", 5, ())
    review_round(ROUND, [item], review=Scripted(reply(FINDING)), journal=path)
    assert rule("organizer", team="team-02").event_type == journal.INCIDENT
    reviewed(path, candidate="b" * 64)  # a new candidate starts clean
    assert rule("organizer").event_type == journal.INCIDENT


def test_unconfirmed_violations_are_the_ones_no_ruling_took_up(tmp_path) -> None:
    path = journal_at(tmp_path)
    reviewed(path)
    found = critic.unconfirmed_violations(path, ROUND, {"team-01": "a" * 64})
    assert [v["finding"] for v in found["team-01"]] == [FINDING]
    confirm_finding(path, ROUND, "team-01", finding=1, reason="r", attribution="strategy")
    assert critic.unconfirmed_violations(path, ROUND, {"team-01": "a" * 64}) == {}
    assert critic.unconfirmed_violations(path, ROUND, {"team-01": "b" * 64}) == {}


def test_review_session_is_the_public_entry_point_on_a_fresh_session(monkeypatch) -> None:
    made: list[object] = []

    class Recording:
        def __init__(self) -> None:
            self.last_argv: list[str] | None = None
            self.last_init = None
            made.append(self)

        def __call__(self, prompt: str) -> str:
            self.last_argv = ["codex", "-p", "--tools", "", prompt[:3]]
            return f"reply to {prompt}"

    monkeypatch.setattr(critic, "CliReviewer", Recording)
    assert critic.review_session("abc") == "reply to abc"
    assert critic.review_session("xyz") == "reply to xyz"
    assert len(made) == 2  # never a shared session
    assert critic.last_session() is made[1]
    assert critic.last_session().last_argv == ["codex", "-p", "--tools", "", "xyz"]


def test_review_round_journals_review_sessions_argv(monkeypatch, tmp_path) -> None:
    class Recording:
        def __init__(self) -> None:
            self.last_argv = ["codex", "-p", "--tools", ""]
            self.last_init = streams.InitInfo.from_event(init_event())

        def __call__(self, prompt: str) -> str:
            return reply(FINDING)

    monkeypatch.setattr(critic, "CliReviewer", Recording)
    path = journal_at(tmp_path)
    review_round(ROUND, [case()], review=critic.review_session, journal=path)
    payload = journal.read(path)[0].payload
    assert payload["argv"] == ["codex", "-p", "--tools", ""]
    assert payload["init"]["tools"] == []
    assert payload["init"]["version"] == "responses-api"


def test_the_round_runner_takes_review_session_as_its_production_reviewer() -> None:
    from crypto_trade.tournament.v8 import round as rounds

    assert rounds.production_review() is critic.review_session




def init_event(**changes):
    result={"type":"system", "subtype":"init", "model":POLICY.agents.model,
            "effort":"max", "codex_version":"responses-api", "cwd":"/work/lane",
            "permissionMode":"never", "tools":[], "agents":[], "skills":[], "plugins":[],
            "mcp_servers":[]}
    result.update(changes)
    return result
