"""Sequential V10 research on the inherited native lifecycle and cumulative budgets."""

from __future__ import annotations

import json
import time

from crypto_trade.tournament.v9 import runtime
from crypto_trade.tournament.v9.artifacts import atomic_json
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
from .recovery import reclaim_socket, recover, require_closed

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
        self.maximum_attempts = 3
        self.activation = None

    def _launch(self, request, spec, **options):
        if (spec.stage / "model.sock").exists():
            self._authorize(spec)
            require_closed(spec.stage)
            reclaim_socket(spec.stage / "model.sock")
        return runtime.launch(request, spec, **options, v10_activation=self.activation)

    def run(self, specs, *, decision):
        if (
            type(decision) is not Activation
            or set(specs) != set(ENGINE_POLICY.teams)
            or any(team != spec.team for team, spec in specs.items())
        ):
            raise PermissionError("a qualified V10 activation and the full field are required")
        for spec in specs.values():
            decision.verify(self.service, spec)
        self.activation = decision
        lock = self.service.organizer._path("research-coordinator.lock")
        with exclusive(lock, synthetic=self.service.organizer.release.synthetic):
            if self.service.checkpoint:
                from .checkpoints import prepare

                prepare(self.service, specs, self.activation.receipt, self.selection_release)
            self.service.prepare_validation()
            results = {}
            for team in ENGINE_POLICY.teams:
                results[team] = self.run_team(specs[team])
                atomic_json(
                    self.service.root / "round-status.json"
                    if self.service.checkpoint
                    else self.service.organizer._path(
                        "round-status", f"{self.service.number}.json"
                    ),
                    dict(
                        round=self.service.number,
                        states={t: s["status"] for t, s in results.items()},
                        remaining_queue=list(
                            ENGINE_POLICY.teams[ENGINE_POLICY.teams.index(team) + 1 :]
                        ),
                        status="running"
                        if team != ENGINE_POLICY.teams[-1]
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
        self._authorize(spec)
        self.service.ledger.prepare(spec.team)
        checkpoint = getattr(self.service, "checkpoint", 0)
        info = self.service.organizer.ledger.selection_info(spec.team, self.service.number)
        with self.service.ledger.transaction() as db:
            row = self.service.organizer.ledger._row(db, spec.team, self.service.number)
            if checkpoint and info is None and not row["closed"]:
                raise PermissionError("selection continuation requires its own host grant")
            if not checkpoint and info is not None and not row["closed"]:
                raise PermissionError("use the existing versioned selection continuation")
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
        for attempt in range(3):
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
            if attempt < 2:
                time.sleep(2**attempt)
        return state

    def _authorize(self, spec):
        if type(self.activation) is not Activation:
            raise PermissionError("V10 requires a qualified activation before resource admission")
        self.activation.verify(self.service, spec)

    def _clock_path(self, spec):
        if self.service.number == 1:
            return self.service.organizer._path("native-clocks", spec.team + ".json")
        return self.service.organizer._path(
            "native-clocks", f"round-{self.service.number}", spec.team + ".json"
        )

    def _prompt(self, role, held, resumed):
        prompt = super()._prompt(role, held, resumed).replace("V9", "V10") + (
            f" This is research round {self.service.number}. Each round has at most "
            f"{self.budget_seconds} active seconds shared by your roles. "
            "Use saved notes and existing artifacts before repeating exploration or SDK reading. "
            "The host verifies the required model and reasoning settings. Prior-round result "
            "IDs can change with organizer binding amendments while source, configuration and "
            "measurements stay the same; use your own numeric feedback and saved work to continue. "
            "Preregister a falsifiable economic mechanism, implement and structurally validate it, "
            "then use bounded main evaluations to improve net performance and stability "
            "at both costs. "
            "Leave time for a complete evaluated submission. Do not freeze a known failing main "
            "while time and main tickets remain for a justified improvement. "
            "In later rounds your own earlier files and allowlisted feedback are "
            "in previous-round/. "
            "Only the last round's frozen main can enter prospective selection; all earlier work "
            "remains research history. No other team's work or future observations are available. "
        )

        if self.service.checkpoint:
            prompt += (
                " This is a single final SELECTION review within the SAME round2 clock. "
                "Strategy development is complete; submitted source/configurations stay immutable. "
                "Read selection-review/feedback.json and own source snapshots. Choose one listed "
                "already evaluated main identity and use t10 freeze IDENTITY once. No new source, "
                "configuration, preregistration or performance trial is authorized. The host runs "
                "the unchanged "
                "four robustness tests, two ablations and causal checks after selection. "
                "All prior time, tickets and known/unknown charges remain. No new hour or round. "
                "Use t10 budget and preserve time for a completed choice. This final instruction "
                "replaces the earlier development task."
            )
        return prompt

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
        if getattr(self.service, "checkpoint", 0):
            info = self.service.organizer.ledger.selection_info(team, self.service.number)
            return dict(identity=info["previous_round"]["main"]) if info else None
        with self.service.ledger.transaction() as db:
            return db.execute(
                "SELECT identity FROM tickets WHERE team=? AND round=? "
                "AND kind IN ('baseline','main') AND status IN ('complete','cached') "
                "ORDER BY rowid DESC LIMIT 1",
                (team, self.service.number),
            ).fetchone()

    def _freeze(self, team, identity):
        return self.service.freeze(team, identity)

    def _frozen_checks(self, team, held, state, state_path):
        checks = self.service.freeze_and_check(team, held["main"])
        self.service.organizer.ledger.close_round(team, self.service.number)
        state.update(
            status="finished" if checks["eligible_for_outer"] else "withdrawn_inner",
            checks=checks,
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
            schema="top40-v10-admission-v1",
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
            remaining_queue=list(ENGINE_POLICY.teams[ENGINE_POLICY.teams.index(team) + 1 :]),
        )
        atomic_json(progress, saved)
        print(json.dumps(receipt), flush=True)
