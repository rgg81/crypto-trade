"""Round-bound inner feedback on the existing causal engine and bounded mailbox protocol."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import time

import pandas as pd

from crypto_trade.tournament.v9.artifacts import atomic_json, digest, snapshot_bundle
from crypto_trade.tournament.v9.broker import cancellation
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.host import TeamDispatcher
from crypto_trade.tournament.v9.ipc_mailbox import MailboxServer
from crypto_trade.tournament.v9.platform import _change, validate_configuration
from crypto_trade.tournament.v9.qualification import qualify
from crypto_trade.tournament.v9.source_review import review

from .native_ledger import NativeLedger
from .policy import ENGINE_POLICY
from .release import artifact


class Dispatcher(TeamDispatcher):
    def operation(self, message):
        result = super().operation(message)
        if message.get("operation") == "validate":
            result.pop("detail", None)  # Synthetic worker text remains organizer-only.
        return result


class RoundService:
    edition = "top40v10"

    def __init__(self, organizer, number, *, checkpoint=0):
        organizer._current()
        if checkpoint not in (0, 1) or checkpoint and number != 2:
            raise ValueError("only one final-round selection checkpoint is supported")
        self.organizer, self.number, self.checkpoint = organizer, number, checkpoint
        parts = ("inner", "rounds", str(number)) + (("selection-1",) if checkpoint else ())
        self.root = organizer._path(*parts)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.ledger = NativeLedger(organizer.ledger, number)
        self.worker, self.validation_data = organizer.worker, None
        self.synthetic = organizer.release.synthetic

    def mailbox(self, endpoint, team):
        if endpoint.namespace != "t10":
            raise ValueError("V10 feedback requires its own mailbox namespace")
        return MailboxServer(endpoint, self, team, dispatcher=Dispatcher)

    def prepare_validation(self):
        from crypto_trade.tournament.v9.validation import prepare

        if self.validation_data is None:
            self.validation_data = prepare(self.root / "validation")

    def worker_for(self, team, configuration):
        if team not in self.organizer.ledger.teams:
            raise ValueError("unknown V10 team")
        return dataclasses.replace(self.worker, configuration=configuration)

    def preregister(self, team, specification):
        self.organizer._current()
        self.ledger.preregister(team, specification)
        return self.ledger.status(team)

    def _result(self, identity, expected):
        path = self.organizer._path("inner", "results", identity + ".json")
        value = json.loads(
            artifact(dict(path=str(path), sha256=expected), synthetic=self.synthetic).read_text()
        )
        if value["identity"] != identity or value["release"] != self.organizer.release.identity:
            raise ValueError("cached inner result binding changed")
        for entry in value.get("artifacts", []):
            artifact(entry, synthetic=self.synthetic)
        return value

    def result(self, team, identity):
        with self.ledger.transaction() as db:
            row = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, self.number, identity),
            ).fetchone()
            if row is None or row["status"] not in ("complete", "cached"):
                raise ValueError("a completed result in this round is required")
            expected = row["result_sha256"]
        return self._result(identity, expected)

    def freeze_and_check(self, team, identity):
        from .frozen import run_checks

        info = self.organizer.ledger.selection_info(team, self.number) if self.checkpoint else None
        if info is not None and identity == info["previous_round"]["main"]:
            self.freeze(team, identity)
            return self.organizer.for_round(self.number).freeze_and_check(team, identity)
        return run_checks(self, team, identity)

    def evaluate(self, team, source, configuration, *, kind="main", automatic=False):
        self.organizer._current()
        if type(automatic) is not bool or kind not in (
            ("robustness", "ablation") if automatic else ("baseline", "main")
        ):
            raise ValueError("diagnostics are reserved for frozen host checks")
        configuration = json.loads(
            json.dumps(validate_configuration(configuration), allow_nan=False)
        )
        plan = self.organizer.release.plan
        if (
            configuration.get("training", {}).get("horizon_days", plan.outcome_horizon_days)
            != plan.outcome_horizon_days
        ):
            raise ValueError("configuration changed the preregistered outcome horizon")
        specification = self.ledger.registration(team)
        if specification is None:
            raise BudgetExceeded("preregister before performance feedback")
        if kind == "main":
            changes = [
                _change(configuration, rule)
                for rule in specification["robustness"] + specification["ablations"]
            ]
            if len({digest(c) for c in [configuration, *changes]}) != 7:
                raise ValueError("all six diagnostic changes must be material and distinct")
        bundle, snapshot = snapshot_bundle(source, self.organizer._path("bundles"), configuration)
        source_sha = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        identity = self.organizer._identity(team, source_sha, configuration)
        core = self.organizer.ledger
        frozen = core.frozen_main(team, self.number) if automatic else None
        if automatic and frozen is None:
            raise BudgetExceeded("automatic diagnostics require the immutable main")
        ticket = core.begin_configuration(team, self.number, identity, kind)
        if ticket["status"] in ("complete", "cached"):
            return self._result(identity, ticket["result_sha256"])
        try:
            remaining = min(
                self.ledger.limits.active_seconds - self.ledger.status(team)["active_seconds"],
                self.ledger.limits.round_seconds - self.ledger.status(team)["round_active_seconds"],
            )
            deadline = time.monotonic() + max(0, remaining)
            next_poll = 0.0

            def check(*, force=False):
                nonlocal next_poll
                now = time.monotonic()
                if not automatic and now >= deadline:
                    raise BudgetExceeded("cumulative research deadline expired")
                # Hourly simulation loops need a deadline check, not an fsync per market hour.
                if not force and now < next_poll:
                    return
                with core.transaction() as db:
                    row = core._row(db, team, self.number)
                    if automatic:
                        if (
                            row["closed"]
                            or row["main"] != frozen["identity"]
                            or db.execute(
                                "SELECT 1 FROM metadata WHERE key='research_closed'"
                            ).fetchone()
                        ):
                            raise BudgetExceeded("frozen diagnostic phase closed")
                    else:
                        core._research(db, row)
                next_poll = now + 0.1

            report = dict(
                report_schema="top40-v10-inner-feedback-v1",
                identity=identity,
                team=team,
                source_sha256=source_sha,
                configuration=configuration,
                bundle=bundle,
                release=self.organizer.release.identity,
                classification="synthetic" if self.synthetic else "actual_executed",
                readiness_evidence=False,
            )
            findings = review("PARAMETERS = " + repr(configuration), asset_names=frozenset())
            findings += review(
                snapshot.read_text(),
                sdk_package="t10sdk",
                asset_names=frozenset(
                    self.organizer.store.exposed_symbols(
                        plan.inner.bounds[0] - pd.Timedelta(hours=1)
                    )
                ),
            )
            status = "rejected"
            if findings:
                report.update(status="ineligible", failures=["source_review"])
            else:
                runs = {}
                artifacts = [dict(path=str(snapshot), sha256=source_sha)]
                directory = self.organizer._path("inner", "paths", identity)
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                with cancellation(check):
                    for cost in (1.0, 2.0):
                        check(force=True)
                        run = run_coupled(
                            snapshot,
                            self.organizer.store,
                            worker=self.worker_for(team, configuration),
                            cost_multiplier=cost,
                            start=plan.inner.bounds[0],
                            end=plan.inner.bounds[1],
                            training_start=plan.training.bounds[0],
                            warmup_start=plan.training.bounds[0] - pd.Timedelta(weeks=52),
                            horizon_days=plan.outcome_horizon_days,
                            refit_weeks=configuration.get("training", {}).get("refit_weeks", 13),
                            config=EngineConfig.from_policy(ENGINE_POLICY),
                            failure_root=self.organizer._path("integrity-failures"),
                        )
                        runs[cost] = run
                        for name, series in (
                            ("hourly", run.simulation.hourly_equity),
                            ("daily", run.simulation.daily_returns),
                        ):
                            path = directory / f"{name}-{cost}.csv"
                            series.to_csv(path)
                            artifacts.append(
                                dict(
                                    path=str(path),
                                    sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                                )
                            )
                        path = directory / f"account-{cost}.json"
                        atomic_json(path, run.simulation.final_state.to_json())
                        artifacts.append(
                            dict(
                                path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest()
                            )
                        )
                    check(force=True)
                verdict = qualify(
                    team,
                    source_sha,
                    runs[1.0].measurements,
                    runs[2.0].measurements,
                    stage="development",
                    integrity_ok=all(r.measurements.invalid_weeks == 0 for r in runs.values()),
                    provenance_ok=True,
                )
                report.update(
                    status=verdict.status,
                    qualification=verdict.as_dict(),
                    artifacts=artifacts,
                    scenarios={
                        str(cost): dict(
                            measurements=dataclasses.asdict(run.measurements),
                            diagnostics=run.diagnostics,
                            book_identity=run.stream.sha256(),
                            learned_identity=run.learned_identity,
                        )
                        for cost, run in runs.items()
                    },
                )
                status = "complete"
            self.organizer._current()
            if hashlib.sha256(snapshot.read_bytes()).hexdigest() != source_sha:
                raise ValueError("immutable inner source changed")
            check(force=True)
            target = self.organizer._path("inner", "results", identity + ".json")
            report = json.loads(json.dumps(report, allow_nan=False))
            atomic_json(target, report)
            core.finish_configuration(
                team,
                self.number,
                identity,
                status=status,
                result_sha256=hashlib.sha256(target.read_bytes()).hexdigest()
                if status == "complete"
                else None,
            )
            return report
        except BaseException as error:
            core.finish_configuration(team, self.number, identity, status="failed")
            atomic_json(
                self.organizer._path("inner", "failures", identity + ".json"),
                dict(
                    identity=identity,
                    team=team,
                    round=self.number,
                    release=self.organizer.release.identity,
                    error_type=type(error).__name__,
                    performance_reported=False,
                ),
            )
            if isinstance(error, Exception) and not isinstance(error, BudgetExceeded):
                raise RuntimeError("inner evaluation requires organizer reconciliation") from error
            raise

    def freeze(self, team, identity):
        self.organizer._current()
        with self.organizer.ledger.transaction() as db:
            ticket = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, self.number, identity),
            ).fetchone()
            if (
                ticket is None
                or ticket["status"] not in ("complete", "cached")
                or ticket["kind"] not in ("main", "baseline")
            ):
                raise BudgetExceeded("freeze requires this round's completed main or baseline")
            expected = ticket["result_sha256"]
        result = self._result(identity, expected)
        source = self.organizer._path("bundles", result["bundle"], "strategy.py")
        if (
            self.checkpoint
            and identity
            == self.organizer.ledger.selection_info(team, self.number)["previous_round"]["main"]
        ):
            self.organizer.ledger.freeze_main(team, self.number, identity)
        self.organizer.retain_candidate(
            team,
            self.number,
            source,
            result["configuration"],
            expected,
            checkpoint=(
                0
                if self.checkpoint
                and identity
                == self.organizer.ledger.selection_info(team, self.number)["previous_round"]["main"]
                else self.checkpoint
            ),
        )
        return dict(
            frozen=True, main=identity, automatic_checks="pending", eligibility_verified=False
        )
