"""Canonical operator recovery on original V12 identities; never a new research allocation."""

from __future__ import annotations

import json
from pathlib import Path

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.store import CausalStore

from .paths import exclusive
from .policy import ROOT, require_runtime
from .release import artifact, load_release
from .service import OrganizerService, file_entry


def recover(
    release_path,
    evidence_root,
    authorization,
    *,
    team,
    number,
    operation,
    identity=None,
    phase=None,
):
    require_runtime()
    release = load_release(release_path)
    lock = "evaluation.lock" if operation == "publication" else "research-coordinator.lock"
    with exclusive(release.root / lock, synthetic=release.synthetic):
        return _recover(
            release_path,
            evidence_root,
            authorization,
            team=team,
            number=number,
            operation=operation,
            identity=identity,
            phase=phase,
        )


def _recover(
    release_path,
    evidence_root,
    authorization,
    *,
    team,
    number,
    operation,
    identity=None,
    phase=None,
):
    from .activation import authorize
    from .coordinator import ResearchCoordinator
    from .launch import specifications
    from .recovery import finalize, require_closed
    from .recovery import recover as recover_actor

    require_runtime()
    release = load_release(release_path)
    if operation == "publication":
        return publication(
            release, evidence_root, authorization, team=team, number=number, phase=phase
        )
    # Recovery cannot create a lane, replace an actor, assign a provider or widen launch authority.
    mapping = release.root / f"stages-{number}.json"
    if not mapping.exists() or team not in json.loads(mapping.read_text())["stages"]:
        raise ValueError("recover only an existing original stage")
    original_request = json.loads(artifact(file_entry(Path(authorization))).read_text())
    teams = original_request.get("teams", [])
    if team not in teams or not set(teams) <= set(json.loads(mapping.read_text())["stages"]):
        raise PermissionError("recovery requires the original existing launch scope")
    specs = specifications(release, number, mapping, teams=teams)
    spec = specs[team]
    require_closed(spec.stage)
    kit = artifact(release.artifacts["kit"]).parent
    organizer = OrganizerService(
        release,
        store=CausalStore.open(artifact(release.artifacts["generation"]).parent),
        evidence_root=evidence_root,
        admission_teams=(team,),
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t12sdk"
        ),
    )
    service = organizer.for_round(number)
    pin = artifact(release.artifacts["toolchain"])
    record = json.loads(pin.read_text())
    coordinator = ResearchCoordinator(
        service,
        toolchain=pin,
        cli=Path(record["cli"]["path"]),
        venv=Path(record["venv"]["path"]),
        evidence_root=evidence_root,
    )
    coordinator.activation = authorize(release, evidence_root, authorization, specs, number)
    if operation == "host":
        state = json.loads((service.root / "sessions" / (team + ".json")).read_text())
        with organizer.ledger.transaction() as db:
            requests = [
                row[0]
                for row in db.execute(
                    "SELECT id FROM requests WHERE team=? AND round=? AND status!='settled'",
                    (team, number),
                )
            ]
        witness = organizer._path("host-closures", team, str(number) + ".json")
        proof = dict(
            schema="top40-v12-witnessed-host-closure-v1",
            release=release.identity,
            stage=str(spec.stage),
            session_sha256=digest(state),
            request_ids=requests,
            processes_closed=True,
            usage_known=False,
            witness="canonical /proc stage closure check",
            stopped_at=organizer.ledger.now(),
        )
        if not witness.exists():
            atomic_json(witness, proof)
        recover_actor(coordinator, spec)
        return dict(host_closed=True, evidence=file_entry(witness), research_resumed=False)
    if operation == "finalize":
        return finalize(coordinator, spec)
    if operation == "ticket":
        witness = organizer._path("host-closures", team, str(number) + ".json")
        artifact(file_entry(witness))
        proof = organizer._path("recoveries", team, str(number), "ticket-" + identity + ".json")
        value = dict(
            schema="top40-v12-ticket-replay-v1",
            team=team,
            round=number,
            identity=identity,
            budget_binding=json.loads(organizer.ledger._clock_binding),
            host_fault=True,
            witness=file_entry(witness),
        )
        if not proof.exists():
            atomic_json(proof, value)
        organizer.ledger.authorize_ticket_replay(team, number, identity, evidence=file_entry(proof))
        return dict(original_ticket=identity, replay_authorized=True, research_resumed=False)
    raise ValueError("unknown recovery operation")


def publication(release, evidence_root, authorization, *, team, number, phase):
    from .data import _copy

    if phase not in ("holdout", "catchup", "catchup-study"):
        raise ValueError("an exact original publication phase is required")
    request_entry = file_entry(Path(authorization))
    request = json.loads(artifact(request_entry, synthetic=release.synthetic).read_text())
    if (
        request.get("action") != "recover_v12_publication"
        or request.get("release") != release.identity
        or request.get("team") != team
        or request.get("round") != number
        or request.get("phase") != phase
        or request.get("user_authorized") is not True
        or not request.get("user_words")
    ):
        raise PermissionError("publication recovery requires its exact operator request")
    kit = artifact(release.artifacts["kit"], synthetic=release.synthetic).parent
    service = OrganizerService(
        release,
        store=CausalStore.open(
            artifact(release.artifacts["generation"], synthetic=release.synthetic).parent
        ),
        evidence_root=evidence_root,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t12sdk"
        ),
    )
    folder = "outer" if phase == "holdout" else phase
    target = service._path(folder + "-results", f"{team}-round-{number}.json")
    attempt = service._path(folder + "-attempts", target.name)
    original = json.loads(artifact(file_entry(target), synthetic=release.synthetic).read_text())
    if original.get("status") != "organizer_incident":
        raise ValueError("completed evidence is never replayed")
    root = service._path("recoveries", "publication", target.parent.name, target.name)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for path, name in (
        (target, "original-result.json"),
        (attempt, "original-attempt.json"),
        (Path(authorization), "request.json"),
    ):
        _copy(path, root / name, file_entry(path)["sha256"])
    proof = dict(
        schema="top40-v12-publication-recovery-v1",
        release=release.identity,
        target=str(target),
        host_fault=True,
        original_result=file_entry(root / "original-result.json"),
        original_attempt=file_entry(root / "original-attempt.json"),
        original_authority=file_entry(root / "request.json"),
    )
    path = root / "authorization.json"
    if path.exists() and json.loads(path.read_text()) != proof:
        raise ValueError("original publication recovery cannot change")
    if not path.exists():
        atomic_json(path, proof)
    return dict(
        original_attempt_preserved=True,
        replay_authorized=True,
        evidence=file_entry(path),
        performance_opened=False,
        research_resumed=False,
    )
