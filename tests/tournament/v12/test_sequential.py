import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.tournament.v12.helpers import fixture_generation, prepared_file

from crypto_trade.tournament.v12 import activation, launch
from crypto_trade.tournament.v12.budgets import ResearchLedger
from crypto_trade.tournament.v12.coordinator import ResearchCoordinator
from crypto_trade.tournament.v12.export import export_kit
from crypto_trade.tournament.v12.native_ledger import NativeLedger
from crypto_trade.tournament.v12.plan import Interval, Plan
from crypto_trade.tournament.v12.policy import OuterPolicy, ResearchLimits, policy_identity
from crypto_trade.tournament.v12.providers import Roster, TeamModel, enroll
from crypto_trade.tournament.v12.release import artifact, load_release
from crypto_trade.tournament.v12.service import file_entry

SOL = TeamModel("openai", "gpt-6.1-sol", "max", "codex")


def partial():
    return Roster(Roster.empty().assignments | {"team-01": SOL})


def test_one_assigned_team_never_assigns_or_substitutes_another():
    roster = partial()
    assert roster.assigned == ("team-01",)
    assert roster.require_transport("team-01") == SOL
    assert roster.team_policy("team-01", ResearchLimits()).agents.researcher_effort == "max"
    with pytest.raises(ValueError, match="this team's provider"):
        roster.require_transport("team-02")
    with pytest.raises(ValueError, match="eight"):
        roster.require_complete()


def test_later_enrollment_preserves_release_and_original_accounting(tmp_path):
    path = prepared_file(tmp_path)
    value = json.loads(path.read_text())
    roster = tmp_path / "roster.json"
    roster.write_text(json.dumps(partial().as_dict()))
    value["artifacts"]["roster"] = file_entry(roster)
    path.write_text(json.dumps(value))
    release = load_release(path)
    original = release.identity
    clock = [1000]
    core = ResearchLedger(
        release.root,
        limits=release.limits,
        synthetic=True,
        binding=dict(release=original),
        now=lambda: clock[0],
    )
    core.prepare_round("team-01", 1)
    core.start("team-01", 1)
    clock[0] += 20
    core.stop("team-01", 1)
    request = tmp_path / "assignment.json"
    decision = dict(
        action="assign_v12_team",
        release=original,
        team="team-02",
        model=dataclasses.asdict(SOL),
        user_selected=True,
        user_words="Team 02 Sol/max",
    )
    request.write_text(json.dumps(decision))
    first = enroll(release, request)
    assert enroll(release, request) == first
    assert release.identity == original and release.roster.assigned == ("team-01", "team-02")
    release.verify()
    assert NativeLedger(core, 1).status("team-01")["active_seconds"] == 20
    request.write_text(json.dumps(decision | dict(user_words="replacement authority")))
    with pytest.raises(ValueError, match="cannot be replaced"):
        enroll(release, request)
    release.verify()  # The original decision bytes were snapshotted.
    (release.root / "outer-batch.json").write_text("{}")
    request.write_text(json.dumps(decision | dict(team="team-03")))
    with pytest.raises(PermissionError, match="already frozen"):
        enroll(release, request)


def test_activation_cannot_start_another_team_or_round(tmp_path, monkeypatch):
    monkeypatch.setattr(activation, "private_root", lambda p: Path(p))
    monkeypatch.setattr(activation, "require_ready", lambda *a, **k: None)
    monkeypatch.setattr(activation, "artifact", lambda e, **k: artifact(e, synthetic=True))
    pin = tmp_path / "toolchain.json"
    pin.write_text("{}")
    marker = tmp_path / "stage.json"
    marker.write_text("{}")
    monkeypatch.setattr(activation, "verify_stage", lambda *a: file_entry(marker))
    release = SimpleNamespace(
        identity="release",
        synthetic=False,
        limits=ResearchLimits(),
        root=tmp_path,
        implementation="source",
        policy="policy",
        plan=SimpleNamespace(identity="plan"),
        roster=Roster(dict.fromkeys(Roster.empty().assignments, SOL)),
        artifacts=dict(toolchain=file_entry(pin)),
    )
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            dict(
                schema="top40-v12-launch-authorization-v1",
                action="start_v12_research",
                release="release",
                user_launch_authorized=True,
                user_words="Start Team 01 only",
                teams=["team-01"],
                rounds=[1],
            )
        )
    )
    spec = SimpleNamespace(team="team-01", stage_root=tmp_path)
    permit = activation.authorize(release, tmp_path, request, {spec.team: spec}, 1)
    service = SimpleNamespace(organizer=SimpleNamespace(release=release), number=1)
    assert set(permit.verify(service, spec)["stages"]) == {"team-01"}
    with pytest.raises(PermissionError, match="activation identity"):
        permit.verify(service, SimpleNamespace(team="team-02"))
    with pytest.raises(PermissionError, match="scope"):
        activation.authorize(release, tmp_path, request, {spec.team: spec}, 2)


def test_coordinator_runs_only_the_explicit_team(tmp_path, monkeypatch):
    monkeypatch.setattr(activation.Activation, "verify", lambda *a: None)
    release = SimpleNamespace(synthetic=True)
    coordinator = object.__new__(ResearchCoordinator)
    coordinator.service = SimpleNamespace(
        number=1,
        prepare_validation=lambda: None,
        organizer=SimpleNamespace(release=release, _path=lambda *p: tmp_path.joinpath(*p)),
    )
    calls = []
    coordinator.run_team = lambda spec: calls.append(spec.team) or dict(status="finished")
    permit = activation.Activation(release, tmp_path, {})
    result = coordinator.run({"team-01": SimpleNamespace(team="team-01")}, decision=permit)
    assert list(result) == calls == ["team-01"]
    status = json.loads((tmp_path / "round-status/1.json").read_text())
    assert status["remaining_queue"] == [] and status["status"] == "complete"


@pytest.mark.parametrize(
    "change,number,all_rounds",
    [
        ({"release": "another-release"}, 1, False),
        ({"schema": "top40-v10-launch-authorization-v1"}, 1, False),
        ({"action": "open_v12_holdout"}, 1, False),
        ({"rounds": [1]}, 2, False),
        ({"rounds": [1]}, 1, True),
    ],
)
def test_invalid_authority_never_creates_participant_stages(
    tmp_path, monkeypatch, change, number, all_rounds
):
    release = SimpleNamespace(
        identity="release",
        synthetic=False,
        limits=ResearchLimits(),
        root=tmp_path / "state",
        roster=Roster(dict.fromkeys(Roster.empty().assignments, SOL)),
    )
    monkeypatch.setattr(launch, "load_release", lambda p: release)
    monkeypatch.setattr(launch, "require_ready", lambda *a, **k: None)
    monkeypatch.setattr(activation, "private_root", lambda p: Path(p))
    monkeypatch.setattr(activation, "artifact", lambda e, **k: artifact(e, synthetic=True))
    monkeypatch.setattr(launch, "specifications", lambda *a, **k: pytest.fail("unauthorized lane"))
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            dict(
                schema="top40-v12-launch-authorization-v1",
                action="start_v12_research",
                release="release",
                user_launch_authorized=True,
                user_words="Team 01 only",
                teams=["team-01"],
                rounds=[1, 2],
            )
            | change
        )
    )
    with pytest.raises(PermissionError):
        launch.start(
            tmp_path / "release.json",
            tmp_path,
            request,
            number=number,
            all_rounds=all_rounds,
            team="team-01",
        )
    assert not list(tmp_path.rglob("stages-*.json"))


def test_round_two_waits_only_for_its_own_previous_round(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    stage = home / ".top40v12-stage"
    stage.mkdir(parents=True)
    generation = fixture_generation(stage, start="2024-01-01", weeks=32, n_symbols=3)
    plan = dataclasses.replace(
        Plan.default(data_sha256=generation.name),
        training=Interval("2024-01-01T00:00:00Z", "2024-07-08T00:00:00Z"),
    )
    limits, outer = ResearchLimits(), OuterPolicy()
    kit = stage / "kits/kit"
    export_kit(kit, python=stage / "venv/bin/python", limits=limits, outer=outer)
    root = stage / "organizer"
    root.mkdir()
    release = SimpleNamespace(
        root=root,
        identity="release",
        synthetic=False,
        plan=plan,
        limits=limits,
        outer=outer,
        policy=policy_identity(limits, outer),
        roster=partial(),
        artifacts=dict(
            generation=file_entry(generation / "manifest.json"),
            kit=file_entry(kit / "manifest.json"),
        ),
    )
    first = launch.specifications(release, 1, root / "stages-1.json", teams=("team-01",))
    core = ResearchLedger(root, limits=limits, binding=dict(release="release"))
    NativeLedger(core, 1).prepare("team-01")
    core.close_round("team-01", 1)
    sessions = root / "inner/rounds/1/sessions"
    sessions.mkdir(parents=True)
    (sessions / "team-01.json").write_text(json.dumps(dict(status="no_completed_main")))
    second = launch.specifications(release, 2, root / "stages-2.json", teams=("team-01",))
    assert set(first) == set(second) == {"team-01"}
    assert first["team-01"].stage != second["team-01"].stage
    with core.transaction() as db:
        assert not db.execute("SELECT 1 FROM rounds WHERE team!='team-01' AND closed=1").fetchone()
    with pytest.raises(ValueError, match="this team's provider"):
        launch.specifications(release, 1, root / "stages-1.json", teams=("team-02",))
