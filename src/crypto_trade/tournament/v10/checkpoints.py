"""One cached-main selection continuation before the prospective research freeze."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import time

from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.platform import participant_feedback

from .paths import private_root
from .recovery import require_closed
from .release import artifact
from .service import file_entry


def _retain(path, value):
    if (
        path.resolve() != path.absolute()
        or path.exists()
        and (not path.is_file() or path.stat().st_nlink != 1)
    ):
        raise ValueError("selection artifacts cannot use aliases")
    if path.exists():
        if json.loads(path.read_bytes()) != value:
            raise ValueError("immutable selection checkpoint changed")
    else:
        atomic_json(path, value)


def prepare(service, specs, activation, release_entry):
    """Caller holds the coordinator lease and has verified every isolated stage."""
    if service.number != 2 or service.checkpoint != 1:
        raise ValueError("selection review belongs only to the final round")
    organizer, core = service.organizer, service.organizer.ledger
    release = organizer.release
    decision_path = service.root / "decision.json"
    activation_body = json.loads(artifact(activation, synthetic=service.synthetic).read_bytes())
    for spec in specs.values():
        require_closed(spec.stage)
    if (organizer.root / "outer-batch.json").exists():
        raise BudgetExceeded("selection cannot follow the prospective research freeze")
    if not decision_path.exists():
        entries, feedback = {}, {}
        with core.transaction() as db:
            rows = db.execute("SELECT * FROM rounds ORDER BY team,number").fetchall()
            if len(rows) != len(core.teams) * 2 or any(
                not r["closed"] or r["running"] is not None for r in rows
            ):
                raise BudgetExceeded("all original research lanes must finish first")
            if (
                db.execute("SELECT 1 FROM tickets WHERE status='begun'").fetchone()
                or db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone()
            ):
                raise BudgetExceeded("unfinished evaluations or frozen research prevent selection")
            cutoff = db.execute("SELECT coalesce(max(rowid),0) FROM tickets").fetchone()[0]
            for team in core.teams:
                if core._resources(db, team, active_only=True)[1]:
                    raise BudgetExceeded("all original inference must be reconciled first")
                row = core._row(db, team, 2)
                state_path = organizer._path("inner", "rounds", "2", "sessions", team + ".json")
                state = json.loads(state_path.read_bytes())
                remaining = max(0, release.limits.round_seconds - core._round_seconds(db, row))
                used = db.execute("SELECT count(*) FROM tickets WHERE team=?", (team,)).fetchone()[
                    0
                ]
                choices = []
                if (
                    state.get("checks", {}).get("eligible_for_outer") is False
                    and row["main"] is not None
                    and remaining > 0
                ):
                    for ticket in db.execute(
                        "SELECT identity FROM tickets WHERE team=? AND round=2 "
                        "AND kind IN ('main','baseline') AND status IN ('complete','cached') "
                        "ORDER BY rowid",
                        (team,),
                    ).fetchall():
                        if ticket[0] == row["main"]:
                            continue
                        try:
                            result, missing = core._selection_main(db, release, team, 2, ticket[0])
                        except BudgetExceeded:
                            continue
                        if used + missing <= release.limits.configurations:
                            choices.append(
                                dict(
                                    identity=ticket[0],
                                    source_sha256=result["source_sha256"],
                                    configuration=result["configuration"],
                                    feedback=participant_feedback(result),
                                    missing_diagnostics=missing,
                                    bundle=result["bundle"],
                                )
                            )
                entries[team] = dict(
                    previous_state=file_entry(state_path),
                    previous_round=dict(row),
                    remaining_seconds=remaining,
                    tickets_remaining=release.limits.configurations - used,
                    allowed_mains=[c["identity"] for c in choices],
                )
                feedback[team] = dict(
                    round=2,
                    task="choose_one_existing_main",
                    previous_main=row["main"],
                    remaining_seconds=remaining,
                    tickets_remaining=release.limits.configurations - used,
                    previous_checks={
                        k: v
                        for k, v in state.get("checks", {}).items()
                        if k
                        in (
                            "eligible_for_outer",
                            "robustness_passed",
                            "integrity_passed",
                            "withdrawal_reason",
                        )
                    },
                    choices=choices,
                )
        decision = dict(
            schema="top40-v10-selection-decision-v1",
            action="one_cached_round2_selection_with_remaining_resources",
            created_at=time.time(),
            authorization=activation_body["request"],
            activation=activation,
            release=release_entry,
            stage_map=file_entry(organizer.root / "stages-2.json"),
            ticket_cutoff=cutoff,
            limits=dataclasses.asdict(release.limits),
            rules=(
                "Same test for all eight teams: failed initial checks, remaining round2 time, "
                "at least one own completed alternative main whose full diagnostics fit the "
                "unchanged edition tickets. One choice; no new source/configuration or later "
                "tuning. Original artifacts and all usage remain."
            ),
            teams=entries,
            feedback=feedback,
        )
        _retain(decision_path, decision)
    decision = json.loads(decision_path.read_bytes())
    if decision["activation"] != activation or decision["release"] != release_entry:
        raise ValueError("selection decision belongs to another activation or release")
    for team in core.teams:
        entry = decision["teams"][team]
        previous = json.loads(
            artifact(entry["previous_state"], synthetic=service.synthetic).read_bytes()
        )
        state_path = service.root / "sessions" / (team + ".json")
        if not entry["allowed_mains"]:
            if not state_path.exists():
                _retain(state_path, previous)
            continue
        proof_path = service.root / "grants" / (team + ".json")
        proof = dict(
            schema="top40-v10-cached-selection-v1",
            team=team,
            round=2,
            limits=decision["limits"],
            decision=file_entry(decision_path),
            release=decision["release"],
            stage_map=decision["stage_map"],
            stage=str(specs[team].stage),
            previous_state=entry["previous_state"],
            previous_checks=file_entry(
                organizer._path("inner", "rounds", "2", "frozen", team, "checks.json")
            ),
            previous_round=entry["previous_round"],
            ticket_cutoff=decision["ticket_cutoff"],
            allowed_mains=entry["allowed_mains"],
        )
        _retain(proof_path, proof)
        lane = private_root(
            specs[team].stage / "lane/selection-review", synthetic=service.synthetic
        )
        lane.mkdir(parents=True, exist_ok=True, mode=0o700)
        own = decision["feedback"][team]
        for choice in own["choices"]:
            source = organizer._path("bundles", choice["bundle"], "strategy.py")
            contents = artifact(
                dict(path=str(source), sha256=choice["source_sha256"]), synthetic=service.synthetic
            ).read_bytes()
            destination = private_root(
                lane / (choice["source_sha256"] + ".py"), synthetic=service.synthetic
            )
            if destination.exists():
                if hashlib.sha256(destination.read_bytes()).hexdigest() != choice["source_sha256"]:
                    raise ValueError("own selection source snapshot changed")
            else:
                destination.write_bytes(contents)
                destination.chmod(0o400)
        _retain(
            lane / "feedback.json",
            {
                **own,
                "choices": [{k: v for k, v in c.items() if k != "bundle"} for c in own["choices"]],
            },
        )
        if not state_path.exists():
            state = previous | dict(
                status="organizer_recovery_required",
                checks=None,
                message=(
                    " Continue this same native session for one cached selection from "
                    "selection-review/feedback.json. No new strategy/source/configuration trials. "
                    "All prior resources and outcomes remain; choose an allowed identity with "
                    "t10 freeze."
                ),
            )
            _retain(state_path, state)
        core.open_selection_checkpoint(team, 2, evidence=file_entry(proof_path))
