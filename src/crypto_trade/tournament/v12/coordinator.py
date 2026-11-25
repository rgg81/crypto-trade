"""Sequential V12 research on the inherited native lifecycle and cumulative budgets."""

from __future__ import annotations

import json
import time

from crypto_trade.tournament.v9 import runtime
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.coordinator import (
    ResearchCoordinator as Lifecycle,
)
from crypto_trade.tournament.v9.coordinator import (
    _synchronize_clock_credit,
    _verified_frozen_local_close,
)

from .activation import Activation
from .paths import exclusive, private_root
from .policy import ENGINE_POLICY, runtime_policy
from .recovery import finalize, reclaim_socket, recover, require_closed

TERMINAL = {"finished", "withdrawn_inner", "no_completed_main"}


class ResearchCoordinator(Lifecycle):
    def __init__(self, service, *, toolchain, cli, venv, evidence_root):
        super().__init__(
            service,
            toolchain=toolchain,
            cli=cli,
            venv=venv,
            evidence_root=evidence_root,
            launch=self._launch,
        )
        self.policy = runtime_policy(service.organizer.release.limits)
        self.budget_seconds = service.ledger.limits.round_seconds
        self.maximum_attempts = 2
        self.activation = None

    def _launch(self, request, spec, **options):
        if (spec.stage / "model.sock").exists():
            self._authorize(spec)
            require_closed(spec.stage)
            reclaim_socket(spec.stage / "model.sock")
        return runtime.launch(request, spec, **options, v12_activation=self.activation)

    def run(self, specs, *, decision):
        if (
            type(decision) is not Activation
            or not specs
            or not set(specs) <= set(ENGINE_POLICY.teams)
            or any(team != spec.team for team, spec in specs.items())
        ):
            raise PermissionError("a qualified V12 activation for the selected teams is required")
        for spec in specs.values():
            decision.verify(self.service, spec)
        self.activation = decision
        self.teams_to_run = tuple(team for team in ENGINE_POLICY.teams if team in specs)
        lock = self.service.organizer._path("research-coordinator.lock")
        with exclusive(lock, synthetic=self.service.organizer.release.synthetic):
            self.service.prepare_validation()
            results = {}
            for team in self.teams_to_run:
                results[team] = self.run_team(specs[team])
                atomic_json(
                    self.service.organizer._path("round-status", f"{self.service.number}.json"),
                    dict(
                        round=self.service.number,
                        states={t: s["status"] for t, s in results.items()},
                        remaining_queue=list(
                            self.teams_to_run[self.teams_to_run.index(team) + 1 :]
                        ),
                        status="running"
                        if team != self.teams_to_run[-1]
                        else "complete"
                        if all(s["status"] in TERMINAL for s in results.values())
                        else "recovery_required",
                        observed_at=time.time(),
                    ),
                )
            return results

    def run_team(self, spec, *, resource_epoch=None):
        if resource_epoch is not None:
            raise ValueError("unknown usage must settle on the original admission before resume")
        self.service.organizer.release.roster.require_transport(spec.team)
        self.policy = self.service.organizer.release.roster.team_policy(
            spec.team, self.service.organizer.release.limits
        )
        self._authorize(spec)
        self.service.ledger.prepare(spec.team)
        with self.service.ledger.transaction() as db:
            row = self.service.organizer.ledger._row(db, spec.team, self.service.number)
            empty_closed = row["closed"] and row["main"] is None
        if empty_closed:
            path = self.service.root / "sessions" / (spec.team + ".json")
            state = json.loads(path.read_text())
            if state.get("team") != spec.team or state.get("status") != "no_completed_main":
                raise ValueError("closed empty round requires its original terminal state")
            return state
        with self.service.ledger.transaction() as db:
            closed = self.service.organizer.ledger._row(db, spec.team, self.service.number)[
                "closed"
            ]
        if closed:
            state = json.loads((self.service.root / "sessions" / (spec.team + ".json")).read_text())
            if state["status"] not in TERMINAL:
                raise ValueError("closed round has no completed outcome")
            return state
        with self.service.ledger.transaction() as db:
            frozen = self.service.organizer.ledger._row(db, spec.team, self.service.number)["main"]
        if frozen is not None:
            return finalize(self, spec)
        for attempt in range(2):
            recover(self, spec)
            state = super().run_team(spec)
            if state["status"] == "no_completed_main":
                self.service.organizer.ledger.close_round(spec.team, self.service.number)
            if state["status"] in TERMINAL:
                break
            require_closed(spec.stage)
            if state["status"] not in (
                "inference_admission_refused",
                "usage_reconciliation_required",
                "organizer_recovery_required",
                "recovery_required",
            ):
                break
            if attempt < 1:
                time.sleep(2**attempt)
        return state

    def _authorize(self, spec):
        if type(self.activation) is not Activation:
            raise PermissionError("V12 requires a qualified activation before resource admission")
        self.activation.verify(self.service, spec)

    def _clock_path(self, spec):
        if self.service.number == 1:
            return self.service.organizer._path("native-clocks", spec.team + ".json")
        return self.service.organizer._path(
            "native-clocks", f"round-{self.service.number}", spec.team + ".json"
        )

    def _prompt(self, role, held, resumed):
        return super()._prompt(role, held, resumed) + (
            f" This is research round {self.service.number}, with at most 3,600 active seconds. "
            "Use your own saved files and prior-round feedback; do not repeat completed work. "
            "Use t12 checkpoint IDENTITY before final freeze to inspect development diagnostics "
            "while time and tickets remain. The best fully qualified candidate from either "
            "round will be retained using development evidence only. No holdout or catch-up "
            "access, feedback, external data or other teams are available."
        )

    def _credit(self, team, clock, segment):
        return _synchronize_clock_credit(
            self.service.ledger,
            team,
            clock,
            segment,
            policy=self.policy,
            seconds=self.budget_seconds,
        )

    def _frozen_close(self, team, handle, receipt):
        return _verified_frozen_local_close(
            self.service,
            team,
            handle,
            receipt,
            policy=self.policy,
            load_main=self.service.result,
        )

    def _last_main(self, team):
        with self.service.ledger.transaction() as db:
            tickets = db.execute(
                "SELECT identity FROM tickets WHERE team=? AND round=? "
                "AND kind IN ('baseline','main') AND status IN ('complete','cached')",
                (team, self.service.number),
            ).fetchall()
        ranked = []
        for row in tickets:
            identity = row["identity"]
            main = self.service.result(team, identity)
            qualification = main.get("qualification", {})
            path = self.service.root / "frozen" / team / identity / "checks.json"
            qualified = False
            if path.exists():
                checks = json.loads(path.read_text())
                if checks["binding"] != dict(
                    main=identity, release=self.service.organizer.release.identity
                ) or checks["result_identity"] != digest(
                    {k: v for k, v in checks.items() if k != "result_identity"}
                ):
                    raise ValueError("checkpoint qualification changed before deadline selection")
                qualified = checks["eligible_for_outer"]
            ranked.append(
                (
                    not qualified,
                    main["status"] != "development_pass",
                    -qualification.get("score", 0.0),
                    qualification.get("drawdown", 1.0),
                    identity,
                )
            )
        return dict(identity=min(ranked)[-1]) if ranked else None

    def _freeze(self, team, identity):
        return self.service.freeze(team, identity)

    def _frozen_checks(self, team, held, state, state_path):
        checks = self.service.freeze_and_check(team, held["main"])
        self.service.organizer.ledger.close_round(team, self.service.number)
        state.update(
            status="finished" if checks["eligible_for_outer"] else "withdrawn_inner",
            checks=checks,
            main=held["main"],
            stopping_reason=state.get(
                "stopping_reason", "participant_froze_main_or_original_deadline"
            ),
            resources_at_close=self.service.ledger.status(team),
            preregistration=self.service.ledger.registration(team),
        )
        atomic_json(state_path, state)
        return state

    def _admitted(self, team, handle, clock, now):
        if type(handle) is not runtime.SessionHandle or not handle.monitor.init_ok:
            raise ValueError("real native admission and heartbeat are required")
        path = self.service.organizer._path("admissions", f"{team}-{self.service.number}.json")
        if path.exists():
            path = self.service.organizer._path(
                "resumptions", f"{team}-{self.service.number}-{clock.open_segment.segment_id}.json"
            )
            if path.exists():
                return
        with handle.relay._lock:
            provider = handle.relay.provider_admission
        if (
            not provider
            or provider["transport_classification"] != "actual_provider_transport"
            or provider["thread_id"] != handle.rpc.thread_id
            or handle.poll() is not None
            or provider["at"] > now
            or clock.remaining(now) <= 0
        ):
            return
        with self.service.ledger.transaction() as db:
            if (
                db.execute(
                    "SELECT 1 FROM requests WHERE id=? AND team=? AND round=?",
                    (provider["request_id"], team, self.service.number),
                ).fetchone()
                is None
            ):
                raise ValueError("provider admission lacks its cumulative resource reservation")
        if not self.service.ledger.status(team)["running"]:
            return
        receipt = dict(
            schema="top40-v12-admission-v1",
            classification="actual_executed",
            team=team,
            round=self.service.number,
            release=self.activation.release.identity,
            activation=self.activation.receipt,
            admitted_at=now,
            heartbeat_at=now,
            session=handle.rpc.thread_id,
            active_seconds=self.service.ledger.status(team)["active_seconds"],
            remaining_seconds=clock.remaining(now),
            provider=provider,
        )
        atomic_json(path, receipt)
        progress = private_root(self.service.organizer.root / "launch-progress.json")
        saved = (
            json.loads(progress.read_text())
            if progress.exists()
            else dict(
                first_team=team,
                first_admitted_at=now,
            )
        )
        saved.update(
            last_admission=receipt,
            remaining_queue=list(self.teams_to_run[self.teams_to_run.index(team) + 1 :]),
        )
        atomic_json(progress, saved)
        print(json.dumps(receipt), flush=True)
