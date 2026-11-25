"""One prepared V12 research start; qualification is read-only on the launch path."""

from __future__ import annotations

import dataclasses
import json
import secrets
import shutil
import sqlite3
from pathlib import Path

from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.jail import Bind, JailSpec
from crypto_trade.tournament.v9.platform import participant_feedback
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v9.store import CausalStore

from .activation import authorize, authorized_request
from .coordinator import TERMINAL, ResearchCoordinator
from .paths import exclusive, private_root
from .policy import ENGINE_POLICY, ROOT, require_runtime
from .readiness import require_ready
from .release import artifact, load_release
from .service import OrganizerService
from .workspace import prepare_stage, verify_stage


def specifications(release, number, path, *, teams=None):
    teams = release.roster.assigned if teams is None else tuple(teams)
    if not teams or not set(teams) <= set(ENGINE_POLICY.teams) or len(set(teams)) != len(teams):
        raise ValueError("select distinct assigned V12 teams")
    for team in teams:
        release.roster.require_transport(team)
    path = private_root(path)
    stage_root = private_root(Path.home() / ".top40v12-stage")
    expected = dict(schema="top40-v12-stage-map-v1", release=release.identity, round=number)
    if path.exists():
        saved = json.loads(path.read_text())
        if any(saved.get(key) != value for key, value in expected.items()):
            raise ValueError("stage map belongs to another prepared release or round")
    else:
        saved = dict(**expected, stages={})
    if not set(saved["stages"]) <= set(ENGINE_POLICY.teams):
        raise ValueError("unknown participant in the stage map")
    specs = {}
    for team, value in saved["stages"].items():
        fields = dict(value)
        fields["stage"], fields["stage_root"] = Path(fields["stage"]), Path(fields["stage_root"])
        fields["cpus"] = tuple(fields["cpus"])
        fields["binds"] = tuple(Bind(**item) for item in fields["binds"])
        spec = JailSpec(**fields)
        if spec.team != team:
            raise ValueError("stage map crosses team identities")
        verify_stage(release, spec, number)
        specs[team] = spec
    if set(teams) <= set(specs):
        return {team: specs[team] for team in teams}
    kit = artifact(release.artifacts["kit"], synthetic=False).parent
    generation = artifact(release.artifacts["generation"], synthetic=False).parent
    training_root = private_root(stage_root / "training")
    training_root.mkdir(exist_ok=True, mode=0o700)
    mount = build_is_mount(generation, training_root, cut=release.plan.training.bounds[1])
    training = training_root / ("is-" + mount)
    previous = None
    if number > 1:
        prior_map = release.root / f"stages-{number - 1}.json"
        if not prior_map.is_file() or not set(teams) <= set(
            json.loads(prior_map.read_bytes())["stages"]
        ):
            raise ValueError("the selected teams' previous-round stages are required")
        with sqlite3.connect(f"file:{release.root / 'research.sqlite'}?mode=ro", uri=True) as db:
            rows = db.execute(
                "SELECT team,closed FROM rounds WHERE number=?", (number - 1,)
            ).fetchall()
        completed = {team: closed for team, closed in rows}
        if not all(completed.get(team) for team in teams):
            raise ValueError("each selected team's previous round must finish first")
        previous = specifications(release, number - 1, prior_map, teams=teams)
    for team in teams:
        if team in specs:
            continue
        spec = prepare_stage(
            team,
            token=secrets.token_hex(24),
            stage_root=stage_root,
            kit=kit,
            training=training,
            plan=release.plan,
            limits=release.limits,
            outer=release.outer,
            round_number=number,
            roster=release.roster,
        )
        verify_stage(release, spec, number)
        if previous is not None:
            old_lane = previous[team].stage / "lane"
            target = spec.stage / "lane/previous-round"
            shutil.copytree(old_lane, target, symlinks=True)
            old_root = release.root / "inner/rounds" / str(number - 1)
            state = json.loads((old_root / "sessions" / (team + ".json")).read_bytes())
            summary = dict(round=number - 1, status=state["status"], evaluations=[])
            with sqlite3.connect(
                f"file:{release.root / 'research.sqlite'}?mode=ro", uri=True
            ) as db:
                tickets = db.execute(
                    "SELECT identity,kind,result_sha256 FROM tickets WHERE team=? AND round=? "
                    "AND status IN ('complete','cached')",
                    (team, number - 1),
                ).fetchall()
            for identity, kind, sha in tickets:
                result = json.loads(
                    artifact(
                        dict(
                            path=str(release.root / "inner/results" / (identity + ".json")),
                            sha256=sha,
                        )
                    ).read_bytes()
                )
                summary["evaluations"].append(
                    dict(
                        kind=kind,
                        configuration=result["configuration"],
                        feedback=participant_feedback(result),
                    )
                )
            summary["checks"] = {
                k: v
                for k, v in state.get("checks", {}).items()
                if k
                in (
                    "eligible_for_outer",
                    "robustness_passed",
                    "integrity_passed",
                    "withdrawal_reason",
                )
            }
            atomic_json(target / "round-feedback.json", summary)
        specs[team] = spec
        saved["stages"][team] = json.loads(json.dumps(dataclasses.asdict(spec), default=str))
        atomic_json(path, saved)
    return {team: specs[team] for team in teams}


def start(release_path, evidence_root, request_path, *, number=1, all_rounds=False, team=None):
    require_runtime()
    release = load_release(release_path)
    teams = (team,) if team is not None else release.roster.assigned
    for selected in teams:
        release.roster.require_transport(selected)
    require_ready(release, evidence_root, teams=teams)
    if type(number) is not int or not 1 <= number <= release.limits.rounds:
        raise ValueError("research round outside the prepared mandate")
    selected_rounds = range(number, release.limits.rounds + 1) if all_rounds else (number,)
    for current in selected_rounds:
        request_path = Path(authorized_request(release, request_path, teams, current)["path"])
    if all_rounds:
        results = {}
        for current in range(number, release.limits.rounds + 1):
            results[str(current)] = start(
                release_path, evidence_root, request_path, number=current, team=team
            )
            if any(state["status"] not in TERMINAL for state in results[str(current)].values()):
                return dict(status="recovery_required", round=current, rounds=results)
        return dict(status="research_rounds_complete", rounds=results)
    root = private_root(release.root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive(root / "preparation.lock"):
        specs = specifications(release, number, root / f"stages-{number}.json", teams=teams)
        activation = authorize(release, evidence_root, request_path, specs, number)
    kit = artifact(release.artifacts["kit"], synthetic=False).parent
    generation = artifact(release.artifacts["generation"], synthetic=False).parent
    organizer = OrganizerService(
        release,
        store=CausalStore.open(generation),
        evidence_root=evidence_root,
        admission_teams=teams,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t12sdk"
        ),
    )
    stage_root = Path.home() / ".top40v12-stage"
    pin = json.loads(artifact(release.artifacts["toolchain"], synthetic=False).read_text())
    toolchain = artifact(
        dict(
            path=str(stage_root / "toolchain.json"),
            sha256=release.artifacts["toolchain"]["sha256"],
        ),
        synthetic=False,
    )
    cli = Path(pin["cli"]["path"])
    coordinator = ResearchCoordinator(
        organizer.for_round(number),
        cli=cli,
        venv=stage_root / "venv",
        toolchain=toolchain,
        evidence_root=evidence_root,
    )
    return coordinator.run(specs, decision=activation)
