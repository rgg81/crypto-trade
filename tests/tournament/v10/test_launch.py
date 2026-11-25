import dataclasses
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.clock import BudgetClock
from crypto_trade.tournament.v9.coordinator import _synchronize_clock_credit
from crypto_trade.tournament.v9.jail import Bind
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v10.activation import Activation, authorize
from crypto_trade.tournament.v10.budgets import ResearchLedger
from crypto_trade.tournament.v10.coordinator import ResearchCoordinator
from crypto_trade.tournament.v10.export import export_kit
from crypto_trade.tournament.v10.native_ledger import NativeLedger
from crypto_trade.tournament.v10.plan import Plan
from crypto_trade.tournament.v10.policy import (
    ENGINE_POLICY,
    OuterPolicy,
    ResearchLimits,
    policy_identity,
    runtime_policy,
)
from crypto_trade.tournament.v10.service import file_entry
from crypto_trade.tournament.v10.workspace import prepare_stage, verify_stage


def test_unqualified_start_never_prepares_stages_or_opens_market_data(tmp_path, monkeypatch):
    import crypto_trade.tournament.v10.launch as module

    monkeypatch.setattr(module, "require_runtime", lambda: None)
    monkeypatch.setattr(module, "load_release", lambda _: object())

    def refuse(*args):
        raise BudgetExceeded("missing current evidence")

    monkeypatch.setattr(module, "require_ready", refuse)
    monkeypatch.setattr(
        module, "specifications", lambda *a: pytest.fail("prepared before qualification")
    )
    monkeypatch.setattr(module, "OrganizerService", lambda *a, **k: pytest.fail("opened service"))
    with pytest.raises(BudgetExceeded, match="missing current"):
        module.start(tmp_path / "release", tmp_path / "evidence", tmp_path / "authorization")


@pytest.fixture
def stage(tmp_path, proposal, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    root = home / ".top40v10-stage"
    root.mkdir(parents=True)
    generated = make_fixture_store(tmp_path / "fixture", n_symbols=3, weeks=72, start="2019-01-07")
    proposal["data_sha256"] = generated.name
    plan = Plan.from_dict(proposal)
    limits = ResearchLimits(rounds=2)
    outer = OuterPolicy(14, 0.1, 0.0, bootstrap_samples=100)
    kit = root / "kits/kit"
    export_kit(kit, python=root / "venv/bin/python", limits=limits, outer=outer)
    mounts = root / "training"
    mounts.mkdir()
    mount = build_is_mount(generated, mounts, cut=plan.training.bounds[1])
    spec = prepare_stage(
        "team-01",
        token="a" * 48,
        stage_root=root,
        kit=kit,
        training=mounts / ("is-" + mount),
        plan=plan,
        limits=limits,
        outer=outer,
    )
    pin = root / "toolchain.json"
    pin.write_text(json.dumps({"cli": {"path": str(root / "bin/codex")}}))
    release = SimpleNamespace(
        synthetic=False,
        plan=plan,
        limits=limits,
        outer=outer,
        identity="1" * 64,
        implementation="2" * 64,
        policy=policy_identity(limits, outer),
        artifacts=dict(kit=file_entry(kit / "manifest.json"), toolchain=file_entry(pin)),
        root=root / "organizer",
    )
    return release, spec


def test_stage_identity_checks_authorized_training_and_forbids_extra_binds(stage, tmp_path):
    release, spec = stage
    expected = verify_stage(release, spec, 1)
    assert expected["sha256"] == file_entry(spec.stage / "stage.json")["sha256"]
    with pytest.raises(ValueError, match="stage identity"):
        verify_stage(release, spec, 2)
    extra = dataclasses.replace(
        spec, binds=(*spec.binds, Bind(tmp_path, "/work/data/extra", False))
    )
    marker = spec.stage / "stage.json"
    saved = json.loads(marker.read_text())
    saved["specification"] = digest(json.loads(json.dumps(dataclasses.asdict(extra), default=str)))
    marker.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match="unauthorized"):
        verify_stage(release, extra, 1)


def test_saved_authorization_is_pinned_and_reused_without_changing_original_clock(
    stage, monkeypatch
):
    import crypto_trade.tournament.v10.activation as module

    release, spec = stage
    request = spec.stage_root / "request.json"
    original = dict(user_launch_authorized=True, user_words="let's start", observed_at="unchanged")
    request.write_text(json.dumps(original))
    # Qualification is a separate tested boundary; this test never launches a native actor.
    monkeypatch.setattr(module, "require_ready", lambda *a: None)

    def stage_entry(release, candidate, number, expected=None):
        return file_entry(spec.stage / "stage.json")

    monkeypatch.setattr(module, "verify_stage", stage_entry)
    specs = {team: SimpleNamespace(team=team) for team in ENGINE_POLICY.teams}
    permit = authorize(release, spec.stage_root, request, specs, 1)
    body = permit.verify(
        SimpleNamespace(organizer=SimpleNamespace(release=release), number=1), spec
    )
    assert json.loads(Path(body["request"]["path"]).read_text()) == original
    request.write_text(json.dumps(original | dict(status="progressed")))
    assert (
        permit.verify(SimpleNamespace(organizer=SimpleNamespace(release=release), number=1), spec)
        == body
    )
    live = spec.stage_root / "toolchain.json"
    original_pin = live.read_bytes()
    live.write_text('{"unqualified":true}')
    with pytest.raises(ValueError, match="digest"):
        permit.verify(SimpleNamespace(organizer=SimpleNamespace(release=release), number=1), spec)
    live.write_bytes(original_pin)
    Path(permit.receipt["path"]).chmod(0o600)
    Path(permit.receipt["path"]).write_text("{}")
    with pytest.raises(ValueError, match="digest"):
        permit.verify(SimpleNamespace(organizer=SimpleNamespace(release=release), number=1), spec)


def test_native_clock_and_credits_remain_cumulative_across_rounds(tmp_path):
    now = SimpleNamespace(value=1_793_285_000.0)
    limits = ResearchLimits(rounds=2)
    core = ResearchLedger(
        tmp_path / "ledger",
        limits=limits,
        synthetic=True,
        now=lambda: now.value,
        binding=dict(fixture="native-clock"),
    )
    first = NativeLedger(core, 1)
    first.prepare("team-01")
    assert not first.status("team-01")["running"]
    policy = runtime_policy(limits)
    clock = BudgetClock(
        tmp_path / "clock.json",
        team="team-01",
        round_id="research",
        budget_seconds=3600,
        policy=policy,
    )
    first.start("team-01")
    clock.start_segment("first", now.value)
    now.value += 20
    clock.end_segment(now.value, stall_seconds=5)
    first.stop("team-01", ended_at=now.value)
    assert _synchronize_clock_credit(first, "team-01", clock, "first", policy=policy) == 5
    assert _synchronize_clock_credit(first, "team-01", clock, "first", policy=policy) == 5
    assert first.status("team-01")["active_seconds"] == 15
    core.close_round("team-01", 1)
    second = NativeLedger(core, 2)
    second.prepare("team-01")
    second.start("team-01")
    reopened = BudgetClock(
        tmp_path / "clock.json",
        team="team-01",
        round_id="research",
        budget_seconds=3600,
        policy=policy,
    )
    reopened.start_segment("second", now.value)
    now.value += 3585
    reopened.heartbeat(now.value, stall_seconds=0)
    assert reopened.remaining(now.value) == 0
    assert second.status("team-01")["active_seconds"] == 3600
    with pytest.raises(BudgetExceeded):
        core.begin_configuration("team-01", 2, "a" * 64, "main")


def test_pending_evaluation_blocks_new_native_clock_admission(tmp_path):
    core = ResearchLedger(tmp_path / "ledger", limits=ResearchLimits(), synthetic=True, binding={})
    core.start("team-01", 1)
    core.begin_configuration("team-01", 1, "a" * 64, "main")
    core.stop("team-01", 1)
    with pytest.raises(BudgetExceeded, match="evaluation"):
        core.start("team-02", 1)


def test_exhausted_teams_can_close_remaining_rounds_without_new_research(tmp_path):
    now = SimpleNamespace(value=1000.0)
    core = ResearchLedger(
        tmp_path / "ledger",
        limits=ResearchLimits(rounds=2),
        synthetic=True,
        binding={},
        now=lambda: now.value,
    )
    for team in ENGINE_POLICY.teams:
        core.start(team, 1)
        now.value += core.limits.active_seconds
        core.close_round(team, 1)
        core.prepare_round(team, 2)
        with pytest.raises(BudgetExceeded, match="exhausted"):
            core.start(team, 2)
        core.close_round(team, 2)
    core.freeze_research()
    assert core.frozen_candidates() == []


def test_closed_empty_round_reuses_its_durable_terminal_state(tmp_path, monkeypatch):
    from crypto_trade.tournament.v9.coordinator import ResearchCoordinator as Lifecycle

    core = ResearchLedger(tmp_path / "ledger", limits=ResearchLimits(), synthetic=True, binding={})
    core.prepare_round("team-01", 1)
    core.close_round("team-01", 1)
    service = SimpleNamespace(
        root=tmp_path / "round",
        number=1,
        ledger=NativeLedger(core, 1),
        organizer=SimpleNamespace(ledger=core, release=SimpleNamespace(limits=core.limits)),
    )
    runner = ResearchCoordinator(
        service, toolchain=tmp_path, cli=tmp_path, venv=tmp_path, evidence_root=tmp_path
    )
    monkeypatch.setattr(runner, "_authorize", lambda spec: None)
    monkeypatch.setattr(Lifecycle, "run_team", lambda *a: pytest.fail("restarted a closed round"))
    target = service.root / "sessions/team-01.json"
    target.parent.mkdir(parents=True)
    state = dict(team="team-01", status="no_completed_main", attempts=0)
    target.write_text(json.dumps(state))
    assert runner.run_team(SimpleNamespace(team="team-01")) == state
    target.write_text(json.dumps(state | dict(status="running")))
    with pytest.raises(ValueError, match="original terminal state"):
        runner.run_team(SimpleNamespace(team="team-01"))


def test_qualification_canary_cannot_become_a_participant_or_a_production_ledger(tmp_path):
    core = ResearchLedger(
        tmp_path / "canary",
        limits=ResearchLimits(),
        binding={},
        synthetic=True,
        organizer_canary=True,
    )
    core.prepare_round("canary-01", 1)
    with pytest.raises(ValueError, match="mandate"):
        core.start("team-01", 1)
    with pytest.raises(ValueError, match="qualification roots"):
        ResearchLedger(
            tmp_path / "production", limits=ResearchLimits(), binding={}, organizer_canary=True
        )
    with pytest.raises(ValueError, match="binding"):
        ResearchLedger(tmp_path / "canary", limits=ResearchLimits(), binding={}, synthetic=True)


def test_coordinator_serializes_the_full_field_and_rejects_swapped_lanes(tmp_path, monkeypatch):
    core = ResearchLedger(tmp_path / "ledger", limits=ResearchLimits(), synthetic=True, binding={})
    service = SimpleNamespace(
        organizer=SimpleNamespace(
            release=SimpleNamespace(limits=core.limits, synthetic=True),
            _path=lambda *parts: tmp_path.joinpath(*parts),
        ),
        ledger=NativeLedger(core, 1),
        number=1,
        checkpoint=0,
        prepare_validation=lambda: None,
    )
    runner = ResearchCoordinator(
        service, toolchain=tmp_path, cli=tmp_path, venv=tmp_path, evidence_root=tmp_path
    )
    permit = Activation(None, None, {})
    monkeypatch.setattr(Activation, "verify", lambda *args: None)
    observed = []
    monkeypatch.setattr(
        runner, "run_team", lambda spec: observed.append(spec.team) or dict(status="fixture")
    )
    specs = {team: SimpleNamespace(team=team) for team in ENGINE_POLICY.teams}
    runner.run(specs, decision=permit)
    assert observed == list(ENGINE_POLICY.teams)
    swapped = specs | {"team-01": specs["team-02"]}
    with pytest.raises(PermissionError):
        runner.run(swapped, decision=permit)


def test_stage_preparation_reuses_verified_lanes_without_rebuilding_training(stage, monkeypatch):
    import crypto_trade.tournament.v10.launch as module

    release, first = stage
    specs = {first.team: first}
    training = next(bind.source for bind in first.binds if bind.target.endswith("/training"))
    kit = Path(release.artifacts["kit"]["path"]).parent
    for index, team in enumerate(ENGINE_POLICY.teams[1:], 1):
        specs[team] = prepare_stage(
            team,
            token=f"{index:048x}",
            stage_root=first.stage_root,
            kit=kit,
            training=training,
            plan=release.plan,
            limits=release.limits,
            outer=OuterPolicy(14, 0.1, 0.0, bootstrap_samples=100),
        )
    path = first.stage_root / "stages.json"
    path.write_text(
        json.dumps(
            dict(
                schema="top40-v10-stage-map-v1",
                release=release.identity,
                round=1,
                stages={
                    team: json.loads(json.dumps(dataclasses.asdict(spec), default=str))
                    for team, spec in specs.items()
                },
            )
        )
    )

    def fail(*a, **k):
        pytest.fail("prepared launch rebuilt a lane or training mount")

    monkeypatch.setattr(module, "prepare_stage", fail)
    monkeypatch.setattr(module, "build_is_mount", fail)
    assert module.specifications(release, 1, path) == specs


def test_launch_binds_the_required_live_toolchain_to_the_qualified_copy(stage, monkeypatch):
    import crypto_trade.tournament.v10.launch as module

    release, spec = stage
    release.root.mkdir()
    pin = release.root / "qualified-toolchain.json"
    pin.write_text(json.dumps(dict(cli=dict(path=str(spec.stage_root / "bin/codex")))))
    (spec.stage_root / "toolchain.json").write_text('{"unqualified":true}')
    generation = release.root / "generation.json"
    generation.write_text("{}")
    release.artifacts.update(toolchain=file_entry(pin), generation=file_entry(generation))
    monkeypatch.setattr(module, "require_runtime", lambda: None)
    monkeypatch.setattr(module, "load_release", lambda path: release)
    monkeypatch.setattr(module, "require_ready", lambda *a: None)
    monkeypatch.setattr(module, "specifications", lambda *a: {})
    monkeypatch.setattr(module, "authorize", lambda *a: object())
    monkeypatch.setattr(module.CausalStore, "open", lambda *a: object())
    monkeypatch.setattr(
        module, "OrganizerService", lambda *a, **kw: SimpleNamespace(for_round=lambda n: n)
    )
    observed = {}

    class Coordinator:
        def __init__(self, service, **options):
            observed.update(options)

        def run(self, specs, *, decision):
            return "fixture"

    monkeypatch.setattr(module, "ResearchCoordinator", Coordinator)
    with pytest.raises(ValueError, match="digest"):
        module.start(None, None, None)
    assert not observed
    live = spec.stage_root / "toolchain.json"
    live.write_bytes(pin.read_bytes())
    assert module.start(None, None, None) == "fixture"
    assert observed["toolchain"] == live


def test_started_requires_provider_ack_reservation_and_live_native_process(stage, monkeypatch):
    import crypto_trade.tournament.v10.coordinator as module

    release, spec = stage
    core = ResearchLedger(release.root, limits=release.limits, binding={}, synthetic=False)
    ledger = NativeLedger(core, 1)
    ledger.prepare(spec.team)
    ledger.start(spec.team)
    host = SimpleNamespace(
        organizer=SimpleNamespace(
            root=release.root, release=release, _path=lambda *p: release.root.joinpath(*p)
        ),
        ledger=ledger,
        number=1,
    )
    runner = ResearchCoordinator(
        host,
        toolchain=spec.stage_root,
        cli=spec.stage_root,
        venv=spec.stage_root,
        evidence_root=spec.stage_root,
    )
    runner.activation = Activation(release, None, {})

    class Handle:
        monitor = SimpleNamespace(init_ok=True)
        rpc = SimpleNamespace(thread_id="fixture-thread")
        relay = SimpleNamespace(_lock=threading.Lock(), provider_admission=None)

        def poll(self):
            return None

    monkeypatch.setattr(module.runtime, "SessionHandle", Handle)
    handle = Handle()
    clock = SimpleNamespace(remaining=lambda _: 3500)
    runner._admitted(spec.team, handle, clock, 100)
    assert not (release.root / "launch-progress.json").exists()
    handle.relay.provider_admission = dict(
        request_id="request",
        thread_id="fixture-thread",
        at=99,
        response_id="fixture-response",
        transport_classification="actual_provider_transport",
    )
    with pytest.raises(ValueError, match="reservation"):
        runner._admitted(spec.team, handle, clock, 100)
    core.reserve_inference(spec.team, 1, "request", input_bound=10, maximum_output=10)
    runner._admitted(spec.team, handle, clock, 100)
    progress = json.loads((release.root / "launch-progress.json").read_text())
    assert progress["first_team"] == spec.team and progress["first_admitted_at"] == 100
    assert progress["last_admission"]["provider"]["request_id"] == "request"


def test_round_two_carries_only_own_lane_and_public_feedback(stage):
    import shutil
    import sqlite3

    from crypto_trade.tournament.v9.artifacts import atomic_json
    from crypto_trade.tournament.v10.launch import specifications

    release, first = stage
    # The fixture's generation is copied into the separate mock runtime root.
    candidates = list(
        (first.stage_root.parent.parent / "fixture").rglob(
            release.plan.data_sha256 + "/manifest.json"
        )
    )
    assert len(candidates) == 1
    generated = first.stage_root / "training-source" / release.plan.data_sha256
    shutil.copytree(candidates[0].parent, generated)
    release.artifacts["generation"] = file_entry(generated / "manifest.json")
    release.root.mkdir()
    old = specifications(release, 1, release.root / "stages-1.json")
    with sqlite3.connect(release.root / "research.sqlite") as db:
        db.execute("CREATE TABLE rounds(team TEXT,number INT,closed INT)")
        db.execute(
            "CREATE TABLE tickets(team TEXT,round INT,identity TEXT,kind TEXT,"
            "status TEXT,result_sha256 TEXT)"
        )
        db.executemany(
            "INSERT INTO rounds VALUES(?,1,1)", [(team,) for team in ENGINE_POLICY.teams]
        )
    state_root = release.root / "inner/rounds/1/sessions"
    state_root.mkdir(parents=True)
    for team, spec in old.items():
        (spec.stage / "lane/note.txt").write_text("own-" + team)
        atomic_json(
            state_root / (team + ".json"),
            dict(status="withdrawn_inner", checks=dict(robustness_passed=False)),
        )
    (old["team-01"].stage / "lane/link").symlink_to(old["team-02"].stage / "lane/note.txt")
    new = specifications(release, 2, release.root / "stages-2.json")
    for team, spec in new.items():
        prior = spec.stage / "lane/previous-round"
        assert (prior / "note.txt").read_text() == "own-" + team
        feedback = json.loads((prior / "round-feedback.json").read_bytes())
        assert feedback == dict(
            round=1, status="withdrawn_inner", evaluations=[], checks=dict(robustness_passed=False)
        )
        assert spec.stage != old[team].stage
    assert (new["team-01"].stage / "lane/previous-round/link").is_symlink()


def test_all_rounds_rejects_an_empty_out_of_range_request(tmp_path, monkeypatch):
    import crypto_trade.tournament.v10.launch as module

    monkeypatch.setattr(module, "require_runtime", lambda: None)
    monkeypatch.setattr(
        module, "load_release", lambda _: SimpleNamespace(limits=ResearchLimits(rounds=2))
    )
    monkeypatch.setattr(module, "require_ready", lambda *a: None)
    with pytest.raises(ValueError, match="outside"):
        module.start(
            tmp_path / "release",
            tmp_path / "evidence",
            tmp_path / "request",
            number=3,
            all_rounds=True,
        )


@pytest.mark.parametrize("interrupted", [False, True])
def test_all_rounds_advances_only_after_the_entire_previous_round_is_terminal(
    tmp_path, monkeypatch, interrupted
):
    import crypto_trade.tournament.v10.launch as module

    original = module.start
    monkeypatch.setattr(module, "require_runtime", lambda: None)
    monkeypatch.setattr(
        module, "load_release", lambda _: SimpleNamespace(limits=ResearchLimits(rounds=2))
    )
    monkeypatch.setattr(module, "require_ready", lambda *a: None)
    called = []

    def single(*args, number):
        called.append(number)
        states = {team: dict(status="withdrawn_inner") for team in ENGINE_POLICY.teams}
        if interrupted:
            states["team-02"]["status"] = "organizer_recovery_required"
        return states

    monkeypatch.setattr(module, "start", single)
    result = original(
        tmp_path / "release", tmp_path / "evidence", tmp_path / "request", all_rounds=True
    )
    assert called == ([1] if interrupted else [1, 2])
    assert result["status"] == ("recovery_required" if interrupted else "research_rounds_complete")
