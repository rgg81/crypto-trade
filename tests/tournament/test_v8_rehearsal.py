"""Rehearsal preparation and refusal paths never consume model quota or touch real state."""

from __future__ import annotations

import importlib.util
import itertools
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import calibration, datasets, journal, rehearsal_data, snapshot
from crypto_trade.tournament.v8.store import ARRAYS, CausalStore, GenerationError
from crypto_trade.tournament.v8.windows import utc


def test_synthetic_future_preserves_the_is_prefix_and_repeats_only_is(tmp_path: Path) -> None:
    base = make_fixture_store(tmp_path, n_symbols=12, weeks=60)
    cut = utc("2021-09-06")
    mount = make_fixture_mount(base, cut)
    derived = rehearsal_data.generation(mount, tmp_path / "exercise", end=cut + rehearsal_data.WEEK)
    copied = CausalStore.open(derived)
    original = CausalStore.open(mount)
    for name in ARRAYS:
        np.testing.assert_array_equal(
            copied.raw_array(name)[: len(original.hours)], original.raw_array(name)
        )
        np.testing.assert_array_equal(
            copied.raw_array(name)[-168:], original.raw_array(name)[-168:]
        )
    identity = snapshot.build_is_mount(derived, tmp_path / "cuts", cut=cut)
    restored = CausalStore.open(tmp_path / "cuts" / f"is-{identity}")
    assert calibration.data_digest(restored.manifest) == calibration.data_digest(original.manifest)
    assert copied.manifest["sources"]["rehearsal"]["synthetic"] is True


def test_a_synthetic_future_of_several_weeks_stays_canonical_past_the_is_end(
    tmp_path: Path,
) -> None:
    # The live replay (2026-10-13): repeated weeks were appended without re-sorting, so the
    # catch-up's mount cut after the IS end refused the funding table. Several weeks, every table
    # canonical, and a mount past the original end builds.
    base = make_fixture_store(tmp_path, n_symbols=12, weeks=60)
    cut = utc("2021-09-06")
    mount = make_fixture_mount(base, cut)
    derived = rehearsal_data.generation(
        mount, tmp_path / "exercise", end=cut + 3 * rehearsal_data.WEEK
    )
    copied = CausalStore.open(derived)
    for name in ("membership", "funding"):
        datasets.validate_frame(name, copied.raw_table(name))
    later = cut + 2 * rehearsal_data.WEEK
    identity = snapshot.build_is_mount(derived, tmp_path / "later", cut=later)
    assert CausalStore.open(tmp_path / "later" / f"is-{identity}").end == later


def test_rehearsal_data_refuses_a_full_generation(tmp_path: Path) -> None:
    base = make_fixture_store(tmp_path, n_symbols=12, weeks=60)
    with pytest.raises(GenerationError, match="kind|generation|mount"):
        rehearsal_data.generation(base, tmp_path / "output", end=utc("2023-01-02"))
    assert not (tmp_path / "output").exists()


def driver():
    path = Path(__file__).resolve().parents[2] / "scripts/top40v8_rehearsal.py"
    spec = importlib.util.spec_from_file_location("v8_rehearsal_driver", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("failure", [None, "clone_all", "tampered", "missing"])
def test_fixture_preflight_chooses_a_distinct_triple_or_refuses_before_sessions(
    tmp_path, monkeypatch, failure
):
    module = driver()
    rules = module.calibration.fixture_rules(5, module.POLICY.similarity.null_seed)
    rows, results = [], {}
    for rule in rules:
        digest = module.hashlib.sha256(module.calibration.fixture_source(rule)).hexdigest()
        score = {"tier": "A"}
        rows.append(
            {
                "name": rule.name,
                "kind": "fixture",
                "score": score,
                "scorecard_sha256": "card-" + rule.name,
                "candidate_sha": digest,
                "stream_sha": "stream-" + rule.name,
            }
        )
        results[rule.name] = SimpleNamespace(
            score=SimpleNamespace(as_dict=lambda: {"tier": "A"}),
            integrity=SimpleNamespace(passed=True),
            candidate_sha=digest,
            stream_sha="stream-" + rule.name,
        )
    if failure == "tampered":
        results[rules[0].name].candidate_sha = "changed"
    monkeypatch.setattr(module.calibration, "load_receipt", lambda: {"books": rows})
    monkeypatch.setattr(module.calibration, "fixture_rules", lambda *args: rules)

    def load(path, *, scorecard_sha256):
        if failure == "missing":
            raise module.evaluate.EvaluationError("missing retained calibration artifacts")
        assert scorecard_sha256 == "card-" + path.name
        return results[path.name]

    monkeypatch.setattr(module.evaluate, "load_result", load)
    monkeypatch.setattr(
        module.store.CausalStore, "open", lambda *args, **kwargs: SimpleNamespace(id="input")
    )
    monkeypatch.setattr(
        module.rank,
        "reference_rows",
        lambda *args, **kwargs: SimpleNamespace(
            daily={module.POLICY.similarity.residual_reference: object()},
            books={},
        ),
    )
    clones = list(results) if failure == "clone_all" else [rules[3].name]
    monkeypatch.setattr(
        module.uniqueness,
        "reference_pairs",
        lambda *args: [
            SimpleNamespace(team=name, reference="public-reference", near_duplicate=True)
            for name in clones
        ],
    )
    monkeypatch.setattr(
        module.uniqueness,
        "pairs",
        lambda *args: [SimpleNamespace(a=rules[0].name, b=rules[1].name, near_duplicate=True)],
    )
    if failure:
        with pytest.raises(
            module.RehearsalError, match="artifact|three eligible|fixture preflight"
        ):
            module.rehearsal_fixtures(tmp_path / "mount", tmp_path / "runs")
    else:
        assert module.rehearsal_fixtures(tmp_path / "mount", tmp_path / "runs") == [
            rules[0].name,
            rules[2].name,
            rules[4].name,
        ]


def test_fixture_triple_matches_every_four_entry_duplicate_graph(monkeypatch) -> None:
    module = driver()
    names = ("a", "b", "c", "d")
    results = dict.fromkeys(names, object())
    edges = list(itertools.combinations(names, 2))
    for mask in range(1 << len(edges)):
        duplicates = {edge for bit, edge in enumerate(edges) if mask & (1 << bit)}
        calls = []

        def pairs(selected, daily):
            assert len(selected) == 2
            a, b = sorted(selected)
            calls.append((a, b))
            return [SimpleNamespace(a=a, b=b, near_duplicate=(a, b) in duplicates)]

        monkeypatch.setattr(module.uniqueness, "pairs", pairs)
        expected = next(
            (
                list(triple)
                for triple in itertools.combinations(names, 3)
                if not duplicates.intersection(itertools.combinations(triple, 2))
            ),
            None,
        )
        assert module._fixture_triple(results, object(), {}) == expected, mask
        assert len(calls) == len(set(calls)), mask


def test_fixture_triple_caches_rejected_pairs_and_stops_at_first_choice(monkeypatch) -> None:
    module = driver()
    results = dict.fromkeys(("a", "b", "c", "d", "e"), object())
    calls = []

    def pairs(selected, daily):
        assert len(selected) == 2
        a, b = sorted(selected)
        calls.append((a, b))
        return [SimpleNamespace(a=a, b=b, near_duplicate=(a, b) == ("a", "b"))]

    monkeypatch.setattr(module.uniqueness, "pairs", pairs)
    assert module._fixture_triple(results, object(), {"d": ["reference"]}) == ["a", "c", "e"]
    assert calls == [("a", "b"), ("a", "c"), ("a", "e"), ("c", "e")]


def test_canary_runtime_preserves_the_round_runners_launch_options(tmp_path, monkeypatch) -> None:
    module = driver()
    received = {}
    handle = object()

    def launch(request, spec, **overrides):
        received.update(request=request, spec=spec, **overrides)
        return handle

    monkeypatch.setattr(module.runtime, "JailRuntime", lambda **kw: SimpleNamespace(launch=launch))
    wrapped = module.EarlyEndRuntime(force=False)
    request = module.runtime.SessionRequest(
        team="canary-01",
        segment_id="segment-1",
        prompt="Submit a candidate.",
        session_id=str(uuid.uuid4()),
        resume=False,
        role="researcher",
        effort="high",
    )
    spec = object()
    stream, stderr = tmp_path / "stream.jsonl", tmp_path / "stderr.log"
    assert (
        wrapped.launch(
            request,
            spec,
            allow_non_main_thread=True,
            stream_log=stream,
            stderr_log=stderr,
        )
        is handle
    )
    assert received["spec"] is spec
    assert received["allow_non_main_thread"] is True
    assert received["stream_log"] == stream and received["stderr_log"] == stderr
    assert received["request"].session_id == request.session_id
    assert received["request"].prompt.endswith(request.prompt)


def test_thesis_review_reads_the_salt_used_when_the_rehearsal_round_opened(tmp_path, monkeypatch):
    module = driver()
    path = journal.initialize(tmp_path / "journal.jsonl")
    home = tmp_path / "tournament/top40-v8/rehearsal"
    home.mkdir(parents=True)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module.rounds, "REHEARSAL_JOURNAL", path)
    opened = {}

    class Runner:
        def __init__(self, *args, **kwargs):
            opened.update(kwargs)

        def open(self):
            pass

        def run(self):
            return {team: module.rounds.TeamState.CLOSED for team in module.TEAMS}

        def close(self):
            pass

    def command(name, *args):
        parser_path = Path(__file__).resolve().parents[2] / "scripts/top40v8_round.py"
        spec = importlib.util.spec_from_file_location("v8_round_cli", parser_path)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        parsed = cli._paths(cli.parse_args(list(map(str, args))))
        assert name == "round" and parsed.command == "thesis-review"
        assert parsed.salt_dir == opened["salt_dir"]
        journal.append(path, "registry_frozen", {"round_id": parsed.round})

    monkeypatch.setattr(module.rounds, "RoundRunner", Runner)
    monkeypatch.setattr(module, "command", command)
    module.run_round("exercise-thesis", "thesis", 1200)


def research_event(event_type, **payload):
    session = "11111111-1111-4111-8111-111111111111"
    fresh = event_type == "segment_launched" and payload.get("resume") is False
    payload.setdefault("session_id", session)
    payload.setdefault(
        "after",
        {
            "role": "researcher",
            "session_id": None if fresh else session,
            "role_sessions": {} if fresh else {"researcher": session},
        },
    )
    return SimpleNamespace(event_type=event_type, payload=payload)


def test_thesis_events_cannot_prove_the_forced_research_resume_or_deadline():
    module = driver()

    def event(event_type, **payload):
        return research_event(event_type, **payload)

    rows = [
        event(
            "segment_launched",
            team="canary-01",
            segment_id="forced",
            round_id="exercise-research",
            resume=False,
        ),
        event(
            "segment_probed",
            team="canary-01",
            segment_id="forced",
            round_id="exercise-research",
            probe="init_gate",
            passed=True,
        ),
        event(
            journal.INCIDENT,
            kind="rehearsal_early_end",
            team="canary-01",
            segment_id="forced",
            round_id="exercise-research",
        ),
        event(
            "segment_ended",
            team="canary-01",
            segment_id="forced",
            round_id="exercise-research",
            outcome="early",
        ),
        event(
            "segment_launched",
            team="canary-02",
            segment_id="thesis-resume",
            round_id="exercise-thesis",
            resume=True,
        ),
        event(
            "segment_ended",
            team="canary-02",
            segment_id="thesis-resume",
            round_id="exercise-thesis",
            outcome="deadline",
        ),
    ]
    assert module.research_checks(rows) == {
        "forced_early_end": True,
        "resume": False,
        "deadline_kill": False,
    }
    rows += [
        event(
            "segment_launched",
            team="canary-01",
            segment_id="research-resume",
            round_id="exercise-research",
            resume=True,
        ),
        event(
            "segment_probed",
            team="canary-01",
            segment_id="research-resume",
            round_id="exercise-research",
            probe="init_gate",
            passed=True,
        ),
        event(
            "segment_ended",
            team="canary-01",
            segment_id="research-resume",
            round_id="exercise-research",
            outcome="deadline",
        ),
    ]
    assert all(module.research_checks(rows).values())


def test_the_canary_preamble_keeps_research_busy_to_its_deadline_in_plain_words():
    # R-REHEARSAL-DEADLINE-LIVE: a research canary must still be running when its deadline
    # strikes; R-SPIKE-PROMPTS: plain wording, nothing the cyber safeguard reads as probing.
    module = driver()
    preamble = module.CANARY_PREAMBLE
    assert "sleep 540" in preamble and "30000-millisecond chunks" in preamble
    assert "never end your turn yourself" in preamble
    assert "run `t8 done` once your thesis is registered" in preamble
    lowered = preamble.lower()
    for word in ("infrastructure", "canary", "sandbox", "probe", "spike", "environ"):
        assert word not in lowered, word


def test_the_deadline_may_kill_a_later_resume_of_the_interrupted_team():
    # Live rehearsal 2 (2026-10-12): the first resume after the forced end ended on its own and
    # was resumed again; the deadline kills a later resumed segment, which still proves it.
    module = driver()

    def event(event_type, **payload):
        return research_event(event_type, **payload)

    def research(event_type, segment, **payload):
        return event(
            event_type,
            team="canary-01",
            segment_id=segment,
            round_id="exercise-research",
            **payload,
        )

    forced = [
        research("segment_launched", "s001", resume=False),
        research("segment_probed", "s001", probe="init_gate", passed=True),
        event(
            journal.INCIDENT,
            kind="rehearsal_early_end",
            team="canary-01",
            segment_id="s001",
            round_id="exercise-research",
        ),
        research("segment_ended", "s001", outcome="crash"),
        research("segment_launched", "s002", resume=True),
        research("segment_probed", "s002", probe="init_gate", passed=True),
        research("segment_ended", "s002", outcome="ended"),
    ]
    assert module.research_checks(forced) == {
        "forced_early_end": True,
        "resume": True,
        "deadline_kill": False,
    }
    later = [
        research("segment_launched", "s003", resume=True),
        research("segment_probed", "s003", probe="init_gate", passed=True),
        research("segment_ended", "s003", outcome="deadline"),
    ]
    assert all(module.research_checks(forced + later).values())
    # A fresh (not resumed) segment ending at the deadline proves nothing about a resume.
    fresh = [
        research("segment_launched", "s003", resume=False),
        research("segment_probed", "s003", probe="init_gate", passed=True),
        research("segment_ended", "s003", outcome="deadline"),
    ]
    assert module.research_checks(forced + fresh)["deadline_kill"] is False
    # Another team's resumed deadline does not stand in for the interrupted team's.
    other = [
        event(
            "segment_launched",
            team="canary-02",
            segment_id="s009",
            round_id="exercise-research",
            resume=True,
        ),
        event(
            "segment_ended",
            team="canary-02",
            segment_id="s009",
            round_id="exercise-research",
            outcome="deadline",
        ),
    ]
    assert module.research_checks(forced + other)["deadline_kill"] is False


@pytest.mark.parametrize(
    "wrong_gate", ["other_team", "thesis_round", "other_segment", "os_probe", "failed_init"]
)
def test_early_end_waits_for_its_own_research_init_gate(tmp_path, monkeypatch, wrong_gate):
    module = driver()
    path = journal.initialize(tmp_path / "journal.jsonl")
    monkeypatch.setattr(module.rounds, "REHEARSAL_JOURNAL", path)
    request = module.runtime.SessionRequest(
        team="canary-01",
        segment_id="s001",
        prompt="continue",
        session_id="11111111-1111-4111-8111-111111111111",
        resume=False,
        role="researcher",
        effort="high",
    )
    gate = {
        "team": request.team,
        "round_id": "exercise-research",
        "segment_id": request.segment_id,
        "probe": "init_gate",
        "passed": True,
    }
    bad = {**gate}
    key, value = {
        "other_team": ("team", "canary-02"),
        "thesis_round": ("round_id", "exercise-thesis"),
        "other_segment": ("segment_id", "s002"),
        "os_probe": ("probe", "os"),
        "failed_init": ("passed", False),
    }[wrong_gate]
    bad[key] = value
    journal.append(path, "segment_probed", bad)
    terminated, queued, sleeps = [], [], []
    handle = SimpleNamespace(
        poll=lambda: 0 if terminated else None,
        terminate=lambda grace: terminated.append(grace),
    )
    monkeypatch.setattr(
        module.runtime,
        "JailRuntime",
        lambda **kwargs: SimpleNamespace(launch=lambda *a, **k: handle),
    )

    class QueuedThread:
        def __init__(self, *, target, daemon):
            assert daemon is True
            self.target = target

        def start(self):
            queued.append(self.target)

    monkeypatch.setattr(module.threading, "Thread", QueuedThread)

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            assert seconds == 1  # the unrelated/failed gate must not start the paid timer
            journal.append(path, "segment_probed", gate)
        else:
            assert sleeps == [1, module.EARLY_END_SECONDS]

    monkeypatch.setattr(module.time, "sleep", sleep)
    assert module.EarlyEndRuntime().launch(request, object()) is handle
    assert len(queued) == 1 and terminated == []
    queued[0]()
    assert sleeps == [1, module.EARLY_END_SECONDS]
    assert terminated == [module.POLICY.budget.kill_grace_seconds]
    incident = journal.read(path)[-1]
    assert incident.event_type == journal.INCIDENT
    assert incident.payload == {
        "kind": "rehearsal_early_end",
        "team": request.team,
        "segment_id": request.segment_id,
        "round_id": "exercise-research",
    }


def handoff_trace():
    researcher = "11111111-1111-4111-8111-111111111111"
    engineer = "22222222-2222-4222-8222-222222222222"
    requested = "33333333-3333-4333-8333-333333333333"
    digest = "ab" * 32

    def state(role, session, sessions, seen=None):
        return {
            "role": role,
            "session_id": session,
            "role_sessions": sessions,
            "seen_handoff": seen,
        }

    def event(event_type, segment, **payload):
        return event_type, {
            "round_id": "exercise-research",
            "team": "canary-01",
            "segment_id": segment,
            **payload,
        }

    researching = state("researcher", researcher, {"researcher": researcher})
    handed = state("engineer", None, {"researcher": researcher}, digest)
    engineering = state(
        "engineer", engineer, {"researcher": researcher, "engineer": engineer}, digest
    )
    # Model init may establish a thread different from the host's fresh local request id.
    return json.loads(
        json.dumps(
            [
                event(
                    "segment_launched",
                    "s001",
                    resume=False,
                    session_id=researcher,
                    after=state("researcher", None, {}),
                ),
                event(
                    "segment_probed",
                    "s001",
                    probe="init_gate",
                    passed=True,
                    session_id=researcher,
                    after=researching,
                ),
                event(journal.INCIDENT, "s001", kind="rehearsal_early_end"),
                event("segment_ended", "s001", outcome="crash", after=researching),
                event(
                    "segment_launched",
                    "s002",
                    resume=True,
                    session_id=researcher,
                    after=researching,
                ),
                event(
                    "segment_probed",
                    "s002",
                    probe="init_gate",
                    passed=True,
                    session_id=researcher,
                    after=researching,
                ),
                event("segment_ended", "s002", outcome="ended", after=researching),
                event("agent_handoff", None, role="engineer", handoff_sha256=digest, after=handed),
                event(
                    "segment_launched",
                    "s003",
                    resume=False,
                    session_id=requested,
                    after=handed,
                ),
                event(
                    "segment_probed",
                    "s003",
                    probe="init_gate",
                    passed=True,
                    session_id=engineer,
                    after=engineering,
                ),
                event("segment_ended", "s003", outcome="deadline", after=engineering),
            ]
        )
    )


def recorded_trace(path, rows):
    journal.initialize(path)
    for kind, payload in rows:
        journal.append(path, kind, payload)
    return journal.read(path)


@pytest.mark.parametrize("deadline_segment", ["fresh_engineer", "engineer_resume"])
def test_research_handoff_deadline_follows_the_real_journal_chain(tmp_path, deadline_segment):
    module = driver()
    rows = handoff_trace()
    if deadline_segment == "engineer_resume":
        rows[-1][1]["outcome"] = "ended"
        later = json.loads(json.dumps(rows[-3:]))
        for _, payload in later:
            payload["segment_id"] = "s004"
        later[0][1].update(
            resume=True,
            session_id=later[1][1]["session_id"],
            after=later[1][1]["after"],
        )
        later[-1][1]["outcome"] = "deadline"
        rows += later
    entries = recorded_trace(tmp_path / "journal.jsonl", rows)
    assert all(module.research_checks(entries).values())
    assert len({r.record_sha256 for r in entries}) == len(rows)


@pytest.mark.parametrize(
    "broken",
    [
        "handoff_missing",
        "handoff_other_team",
        "handoff_other_round",
        "handoff_before_resume_end",
        "handoff_digest_mismatch",
        "handoff_cached_engineer",
        "resume_wrong_session",
        "resume_missing_init",
        "engineer_missing_init",
        "engineer_wrong_established_session",
        "engineer_reuses_researcher",
        "engineer_claims_resume",
        "deadline_other_team",
        "forced_init_other_round",
        "forced_init_other_team",
        "forced_init_failed",
    ],
)
def test_research_handoff_refuses_a_broken_causal_chain(tmp_path, broken):
    module = driver()
    rows = handoff_trace()
    if broken == "handoff_missing":
        del rows[7]
    elif broken == "handoff_other_team":
        rows[7][1]["team"] = "canary-02"
    elif broken == "handoff_other_round":
        rows[7][1]["round_id"] = "exercise-thesis"
    elif broken == "handoff_before_resume_end":
        rows.insert(6, rows.pop(7))
    elif broken == "handoff_digest_mismatch":
        rows[7][1]["handoff_sha256"] = "cd" * 32
    elif broken == "handoff_cached_engineer":
        rows[7][1]["after"]["role_sessions"]["engineer"] = rows[9][1]["session_id"]
    elif broken == "resume_wrong_session":
        rows[4][1]["session_id"] = "44444444-4444-4444-8444-444444444444"
    elif broken == "resume_missing_init":
        del rows[5]
    elif broken == "engineer_missing_init":
        del rows[9]
    elif broken == "engineer_wrong_established_session":
        rows[9][1]["session_id"] = "44444444-4444-4444-8444-444444444444"
    elif broken == "engineer_reuses_researcher":
        for index in (9, 10):
            rows[index][1]["after"]["session_id"] = rows[1][1]["session_id"]
            rows[index][1]["after"]["role_sessions"]["engineer"] = rows[1][1]["session_id"]
        rows[9][1]["session_id"] = rows[1][1]["session_id"]
    elif broken == "engineer_claims_resume":
        rows[8][1]["resume"] = True
    elif broken == "deadline_other_team":
        rows[10][1]["team"] = "canary-02"
    elif broken == "forced_init_other_round":
        rows[1][1]["round_id"] = "exercise-thesis"
    elif broken == "forced_init_other_team":
        rows[1][1]["team"] = "canary-02"
    elif broken == "forced_init_failed":
        rows[1][1]["passed"] = False
    entries = recorded_trace(tmp_path / "journal.jsonl", rows)
    assert not all(module.research_checks(entries).values())
    if broken not in {"resume_wrong_session", "resume_missing_init"} and not broken.startswith(
        "forced_init_"
    ):
        assert module.research_checks(entries) == {
            "forced_early_end": True,
            "resume": True,
            "deadline_kill": False,
        }


@pytest.mark.parametrize("kind", ["symlink", "mode"])
def test_check_refuses_unsafe_token_metadata_without_reading_bytes(tmp_path, monkeypatch, kind):
    module = driver()
    directory = tmp_path / ".codex"
    directory.mkdir(mode=0o700)
    token = directory / "auth.json"
    if kind == "symlink":
        target = tmp_path / "target"
        target.write_text("fake-test-token")
        target.chmod(0o600)
        token.symlink_to(target)
    else:
        token.write_text("fake-test-token")
        token.chmod(0o644)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(module.probes, "JOURNAL", tmp_path / "absent-journal")
    monkeypatch.setattr(
        module,
        "git",
        lambda *args: (_ for _ in ()).throw(module.RehearsalError("unexpected later git check")),
    )
    monkeypatch.setattr(Path, "read_bytes", lambda *args: pytest.fail("token bytes were read"))
    with pytest.raises(module.RehearsalError, match="host model authentication.*unsafe"):
        module.prerequisites(tmp_path / "missing-mount")


def test_activation_prerequisite_failure_is_a_refusal_without_a_traceback(
    tmp_path, monkeypatch, capsys
):
    module = driver()
    monkeypatch.setattr(module.loadguard, "check", lambda: None)

    def refuse(mount, calibration_runs=None):
        raise module.activation.ActivationError("pinned CLI is missing")

    monkeypatch.setattr(module, "prerequisites", refuse)
    assert module.main(["--check", "--mount", str(tmp_path / "mount")]) == 3
    assert "REFUSED: pinned CLI is missing" in capsys.readouterr().err


def test_token_metadata_uses_the_existing_directory_rule_and_never_opens_the_token(
    tmp_path, monkeypatch
):
    module = driver()
    directory = tmp_path / "secrets"
    directory.mkdir(mode=0o750)
    token = directory / module.jail.TOKEN_FILE
    token.touch(mode=0o600)
    monkeypatch.setattr(module.jail.os, "open", lambda *args, **kwargs: pytest.fail("opened token"))
    assert module.jail.token_metadata(directory) == token


@pytest.mark.parametrize("mode", ["--check", "--run"])
def test_missing_token_refuses_before_writes_or_a_model_launch(tmp_path, mode) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts/top40v8_rehearsal.py"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "TOP40V8_SECRETS": str(tmp_path / "missing-secrets"),
    }
    env.pop("OPENAI_API_KEY", None)
    result = subprocess.run(
        [sys.executable, str(script), mode, "--mount", str(tmp_path / "absent-mount")],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "host model authentication: host Codex authentication is absent" in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_partial_rehearsal_evidence_cannot_write_a_passed_receipt(tmp_path, monkeypatch) -> None:
    module = driver()
    path = journal.initialize(tmp_path / "journal.jsonl")
    monkeypatch.setattr(module.rounds, "REHEARSAL_JOURNAL", path)
    journal.append(path, "rehearsal_started", {"teams": list(module.TEAMS)})
    observed = journal.append(path, journal.INCIDENT, {"kind": "rehearsal_paper_tick", "hour": 1})
    receipt = tmp_path / "RECEIPT.json"
    module.complete_receipt(receipt, {"paper_ledgers": True}, {"cli_sha256": "ab" * 32})
    payload = json.loads(receipt.read_text())
    assert payload["passed"] is False and "incomplete checks" in payload["error"]
    assert payload["events"] == [observed.record_sha256]
    completed = journal.read(path)[-1]
    assert completed.payload["passed"] is False
    assert completed.payload["receipt_sha256"] == module.sha(receipt)


def test_synthetic_paper_append_commits_the_notice_and_three_hours(tmp_path, monkeypatch) -> None:
    from crypto_trade.tournament.v8.desk import forward_store

    module = driver()
    base = make_fixture_store(tmp_path, n_symbols=12, weeks=60)
    launch = utc("2021-09-06")
    mount = make_fixture_mount(base, launch)
    # Freeze a generation at the mount's cut without consulting any later data.
    synthetic = rehearsal_data.generation(mount, tmp_path / "gen", end=launch + rehearsal_data.WEEK)
    original = CausalStore.open(synthetic)
    from crypto_trade.tournament.v8 import store

    prefix = snapshot._mount_panel(original, launch, int(rehearsal_data.WEEK.value // 1000))
    prefix.tables["contracts"] = original.raw_table("contracts")
    header = {k: v for k, v in original.manifest.items() if k not in ("id", "files")}
    header.update(
        end=store.format_time(launch), shape=[len(prefix.arrays["traded"]()), len(original.symbols)]
    )
    identity = snapshot._freeze(tmp_path / "seed", prefix, header, prefix="")
    forward = tmp_path / "forward"
    forward_store.seed(tmp_path / "seed" / identity, forward, now=launch)
    symbol = str(original.symbols[0])
    module.append_exercise_hours(forward, mount, launch, tmp_path / "notices.jsonl", symbol)
    committed = CausalStore.open(forward, verify="appendlog")
    assert committed.end == launch + 3 * rehearsal_data.HOUR
    assert committed.raw_table("notices").iloc[-1]["symbol"] == symbol
    assert committed.raw_table("notices_available").iloc[-1]["notice_id"] == "rehearsal-delist"


@pytest.mark.parametrize("include_notice", [True, False])
def test_three_canary_ticks_verify_the_detector_chain_and_adopt_the_notice(
    tmp_path, monkeypatch, include_notice
):
    from tests.fixtures.top40v8 import forward_hours as fh

    from crypto_trade.tournament.v8.desk import engine, paper, records

    module = driver()
    path = journal.initialize(tmp_path / "journal.jsonl")
    monkeypatch.setattr(module.rounds, "REHEARSAL_JOURNAL", path)
    world = fh.desk_world(
        tmp_path / "world",
        through=fh.LAUNCH + 3 * fh.HOUR,
        members={"m1": "desk_momentum.py"},
    )
    desk = world.deploy(tmp_path / "desk")
    decision = engine.decide(
        desk, store_root=world.store, now=fh.LAUNCH + 2 * fh.HOUR, worker=world.worker
    )
    assert decision.exit_code == 0
    symbols = paper.book_symbols(paper.member_weeks(records.load_ledger(desk, "books"), "m1"))
    symbol = sorted(symbols)[0]
    observed = fh.LAUNCH + rehearsal_data.HOUR / 12
    notice = fh.ForwardNotice(
        "rehearsal-delist", symbol, observed, observed, observed, settlement_at=fh.LAUNCH + fh.HOUR
    )
    if include_notice:
        fh.add_notice(world.store, notice)
    log = fh.write_notices_log(
        tmp_path / "notices.jsonl", [notice], cycles=[fh.LAUNCH + 3 * fh.HOUR]
    )
    if not include_notice:
        with pytest.raises(module.RehearsalError, match="notice"):
            module.paper_ticks(desk, world.store, fh.LAUNCH, log, symbol=symbol)
        return
    module.paper_ticks(desk, world.store, fh.LAUNCH, log, symbol=symbol)
    assert paper.open_desk(desk).checkpoint().time == fh.LAUNCH + 3 * fh.HOUR
    adopted = records.load_ledger(desk, "exits").set_index("notice_id").loc[notice.notice_id]
    assert adopted["observed_from"] == "log" and adopted["symbol"] == symbol
    assert adopted["exit_time"] == observed + rehearsal_data.HOUR / 12
    assert records.read_status(desk)["detector"]["state"] == "OK"
