"""Host evaluation service: immutable tickets, bounded feedback and frozen diagnostics."""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import time
from pathlib import Path

import pandas as pd

from . import metrics
from .artifacts import atomic_json, digest, snapshot_bundle
from .broker import cancellation
from .budgets import BudgetExceeded, ResearchLedger
from .coupled import run_coupled
from .partitions import bind_windows
from .policy import POLICY, policy_sha256
from .qualification import check_robustness, qualify
from .reports import write_report
from .simulation import btc_regimes
from .snapshot import verify_generation
from .source_review import review
from .verification import implementation_identity, verify_strategy
from .windows import Stage


def validate_configuration(configuration):
    import math
    import re

    count = [0]
    if (
        not isinstance(configuration, dict)
        or len(json.dumps(configuration, allow_nan=False)) > 16384
    ):
        raise ValueError("configuration must be a bounded hyperparameter object")

    def visit(value, depth=0):
        if depth > 4:
            raise ValueError("configuration nesting exceeds the review envelope")
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", key):
                    raise ValueError("configuration keys must be short named controls")
                visit(item, depth + 1)
        elif isinstance(value, list):
            if len(value) > 8:
                raise ValueError("configuration arrays are not market-data payloads")
            for item in value:
                visit(item, depth + 1)
        else:
            count[0] += 1
            if count[0] > 64:
                raise ValueError("too many configuration controls")
            if value is None or type(value) is bool:
                return
            if type(value) in (int, float) and math.isfinite(value) and abs(value) <= 2**53:
                return
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", value):
                return
            raise ValueError("configuration values must be bounded scalar controls")

    visit(configuration)
    return configuration


def _change(configuration, rule):
    """Apply a predeclared control perturbation; refuse rounded no-ops and hidden grids."""
    result = json.loads(json.dumps(configuration, allow_nan=False))
    if not isinstance(rule, dict) or set(rule) not in (
        {"parameter", "relative"},
        {"parameter", "value"},
    ):
        raise ValueError("a diagnostic rule changes exactly one named active control")
    parts = rule["parameter"].split(".")
    value = result
    for part in parts[:-1]:
        value = value[part]
    key = parts[-1]
    old = value[key]
    if "relative" in rule:
        if abs(rule["relative"]) != POLICY.evidence.perturbation or type(old) not in (int, float):
            raise ValueError(
                "continuous robustness perturbations must be material plus/minus 20 percent"
            )
        new = old * (1 + rule["relative"])
        value[key] = round(new) if type(old) is int else new
    else:
        value[key] = rule["value"]
    if old == value[key]:
        raise ValueError("diagnostic perturbation is unchanged after rounding")
    return result


def validate_preregistration(specification):
    """Approve the standard rule contract automatically, without performance or tuning advice.

    Whether declared controls are active in the final source is a separate frozen audit.
    """
    import re

    if not isinstance(specification, dict) or set(specification) != {
        "hypothesis",
        "falsifier",
        "robustness",
        "ablations",
    }:
        raise ValueError("complete preregistration required")
    for key in ("hypothesis", "falsifier"):
        if not isinstance(specification[key], str) or not 1 <= len(specification[key]) <= 4096:
            raise ValueError("bounded hypothesis and falsifier required")
    for kind, count in (("robustness", 4), ("ablations", 2)):
        rules = specification[kind]
        if (
            not isinstance(rules, list)
            or len(rules) != count
            or len({digest(rule) for rule in rules}) != count
        ):
            raise ValueError("distinct preregistered diagnostic rules required")
        for rule in rules:
            if not isinstance(rule, dict) or set(rule) not in (
                {"parameter", "relative"},
                {"parameter", "value"},
            ):
                raise ValueError("one named diagnostic control required")
            if not isinstance(rule["parameter"], str) or not re.fullmatch(
                r"[A-Za-z][A-Za-z0-9_]{0,31}(?:\.[A-Za-z][A-Za-z0-9_]{0,31}){0,3}",
                rule["parameter"],
            ):
                raise ValueError("bounded dotted control name required")
            if "relative" in rule:
                if (
                    kind != "robustness"
                    or type(rule["relative"]) not in (int, float)
                    or abs(rule["relative"]) != POLICY.evidence.perturbation
                ):
                    raise ValueError(
                        "standard robustness changes must be plus/minus twenty percent"
                    )
            else:
                validate_configuration({"value": rule["value"]})
    return specification


def _reject_unobserved_candidate(function):
    """One ordinary failed candidate, with a private receipt and no invented performance."""
    import functools

    @functools.wraps(function)
    def checked(self, team, path, configuration, identity, **kwargs):
        from .coupled import record_unobserved_failure
        from .unobserved import UnobservedTradeDataError

        try:
            return function(self, team, path, configuration, identity, **kwargs)
        except UnobservedTradeDataError as error:
            receipt = record_unobserved_failure(
                self.root / "integrity-failures",
                error,
                source=path,
                store=self.store,
                context=dict(
                    team=team,
                    identity=identity,
                    configuration=configuration,
                    stage=kwargs.get("stage", "development"),
                    implementation=self.implementation,
                    runtime=self.runtime_identity,
                    policy=policy_sha256(),
                    execution_failure=getattr(error, "failure_receipt", None),
                ),
            )
            return dict(
                identity=identity,
                source_sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                configuration=configuration,
                status="ineligible",
                failures=["unobserved_trade_data"],
                integrity_failure=receipt,
                report_schema="top40-v9-development-feedback-v1",
                classification="synthetic" if self.synthetic else "actual_executed",
            )

    return checked


class EvaluationService:
    """Each socket binds a single team; team identity is never read from its request body."""

    def __init__(
        self,
        root,
        *,
        store,
        windows,
        worker,
        runtime_identity,
        provenance_receipt=None,
        synthetic=False,
        base_generation=None,
        freshness_receipt=None,
    ):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.ledger = ResearchLedger(self.root / "research.sqlite")
        self.store, self.windows, self.worker = store, windows, worker
        if not runtime_identity:
            raise ValueError("pinned runtime identity required")
        self.validation_data = None
        self.team_cpus = {}
        self.runtime_identity = runtime_identity
        self.implementation = implementation_identity()
        self.synthetic = synthetic
        self.provenance_verified = False
        self.freshness_verified = False
        if store.kind == "forward":
            from .store import CausalStore

            CausalStore.open(store.root, verify="appendlog")
        else:
            verify_generation(store.root, expected_id=store.id)
        if provenance_receipt is not None:
            from .build_chain import verify

            with bind_windows(windows):
                generation = (
                    store.root
                    if store.kind != "forward"
                    else Path(base_generation or "/missing-v9-base-generation")
                )
                if store.kind == "forward":
                    if verify_generation(generation)["id"] != store.manifest["base"]:
                        raise ValueError("forward store does not extend this provenance generation")
                verify(Path(provenance_receipt), generation=generation)
            self.provenance_verified = True

        if windows.mode == "fresh_holdout":
            from .acquire.notice_availability import require_fresh_eligible
            from .inactive_funding import require_fresh_eligible as require_fresh_funding

            require_fresh_funding(store)
            require_fresh_eligible(store)
            if freshness_receipt is None:
                raise ValueError(
                    "fresh economic qualification requires a verified exposure-lineage receipt"
                )
            path = Path(freshness_receipt)
            body = path.read_bytes()
            receipt = json.loads(body)
            calendar = digest({key: value.isoformat() for key, value in windows.edges.items()})
            if (
                hashlib.sha256(body).hexdigest() != windows.lineage_receipt
                or receipt.get("schema") != "top40-v9-window-lineage-v1"
                or receipt.get("calendar") != calendar
                or receipt.get("untouched_holdout") is not True
                or not receipt.get("exposure_inventory")
                or not receipt.get("independent_review_receipt")
            ):
                raise ValueError("window freshness is not attested for this exact calendar")
            self.freshness_verified = True

    def prepare_validation(self):
        from .validation import prepare

        if self.validation_data is None:
            self.validation_data = prepare(self.root / "validation-data")

    def preregister(self, team, specification):
        validate_preregistration(specification)
        self.ledger.preregister(team, specification)
        self.ledger.approve_preregistration(
            team,
            json.dumps(
                dict(
                    review="automatic standard diagnostic-rule contract review",
                    specification=digest(specification),
                    policy=policy_sha256(),
                    active_source_controls="separate immutable-source audit required after freeze",
                )
            ),
        )
        return self.ledger.status(team)

    def assign_cpu(self, team, cpu):
        if team not in POLICY.teams or cpu not in (18, 19):
            raise ValueError("invalid V9 research slot")
        self.team_cpus[team] = cpu

    def worker_for(self, team, configuration):
        return dataclasses.replace(
            self.worker,
            configuration=configuration,
            cpus=(self.team_cpus[team],) if team in self.team_cpus else self.worker.cpus,
        )

    def freeze(self, team, identity):
        with self.team_lock(team):
            self.ledger.freeze(team, identity)
        return dict(frozen=True, main=identity, automatic_checks="queued")

    @contextlib.contextmanager
    def team_lock(self, team):
        if team not in POLICY.teams:
            raise ValueError("unknown team")
        path = self.root / "team-locks" / (team + ".lock")
        path.parent.mkdir(exist_ok=True, mode=0o700)
        with path.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def _identity(self, source_sha, configuration, stage="development", through=None, *, team):
        return digest(
            dict(
                source=source_sha,
                team=team,
                configuration=configuration,
                stage=stage,
                through=through,
                windows=self.windows.sha256,
                data=self.store.id,
                policy=policy_sha256(),
                runtime=self.runtime_identity,
                implementation=self.implementation,
                initial="flat_100000",
                learned_state="replay_from_first_fit",
                seed=POLICY.runtime.run_seed,
            )
        )

    def evaluate(self, team, source, configuration, *, kind="main", automatic=False):
        if kind not in ("baseline", "main") and not automatic:
            raise ValueError("diagnostics are generated by the host after main freeze")
        if implementation_identity() != self.implementation:
            raise ValueError("V9 implementation changed; restart on a newly pinned identity")
        validate_configuration(configuration)
        if not self.synthetic and not automatic and kind == "main":
            with self.ledger.transaction() as db:
                row = self.ledger._team(db, team)
                rules = validate_preregistration(json.loads(row["prereg"]))
            changes = [
                _change(configuration, rule) for rule in rules["robustness"] + rules["ablations"]
            ]
            if len({digest(value) for value in [configuration, *changes]}) != 7:
                raise ValueError(
                    "all six diagnostic changes must be material and distinct before feedback"
                )
        bundle, snapshot = snapshot_bundle(source, self.root / "bundles", configuration)
        source_sha = json.loads((self.root / "bundles" / (bundle + ".json")).read_text())["source"]
        identity = self._identity(source_sha, configuration, team=team)
        lock = self.root / "locks" / (identity + ".lock")
        lock.parent.mkdir(exist_ok=True, mode=0o700)
        with self.team_lock(team), lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            ticket = self.ledger.begin_configuration(team, identity, kind)
            if ticket.get("result") is not None:
                return json.loads(ticket["result"])
            status = self.ledger.status(team)
            deadline = (
                None if automatic else time.monotonic() + max(0, 3600 - status["active_seconds"])
            )
            last_check = [0.0]

            def check():
                if deadline is None:
                    return
                now = time.monotonic()
                if now >= deadline:
                    raise BudgetExceeded("shared research deadline expired")
                if now - last_check[0] >= 0.1:
                    current = self.ledger.status(team)
                    last_check[0] = now
                    if (
                        current["frozen"]
                        or not current["running"]
                        or current["active_seconds"] >= 3600
                    ):
                        raise BudgetExceeded("research stopped or frozen during evaluation")

            with cancellation(check):
                result = self._run(team, snapshot, configuration, identity)
                result.setdefault("configuration", configuration)
                check()
            # First responses and exact cache hits must expose identical JSON values.
            result = json.loads(json.dumps(result, allow_nan=False))
            atomic_json(self.root / "results" / (identity + ".json"), result)
            self.ledger.finish_configuration(team, identity, result)
            return result

    @_reject_unobserved_candidate
    def _run(
        self, team, path, configuration, identity, *, stage="development", frozen_finalists=None
    ):
        worker = self.worker_for(team, configuration)
        source_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        configuration_findings = review(
            "PARAMETERS = " + repr(configuration), asset_names=frozenset()
        )
        findings = configuration_findings + review(
            path.read_text(),
            asset_names=frozenset(
                self.store.exposed_symbols(
                    self.windows.edges["development"] - pd.Timedelta(hours=1)
                )
            ),
        )
        source_ok = not findings
        if not source_ok:
            # Never echo arbitrary worker/source strings through evaluation errors.
            return dict(
                identity=identity,
                source_sha256=source_sha,
                status="ineligible",
                failures=["source_review"],
                report_schema="top40-v9-development-feedback-v1",
            )
        runs = {}
        start, end = self.windows.bounds(stage)
        with bind_windows(self.windows):
            for cost in (1.0, 2.0):
                runs[cost] = run_coupled(
                    path,
                    self.store,
                    start=start,
                    end=end,
                    worker=worker,
                    cost_multiplier=cost,
                    training_start=self.windows.edges["training"],
                    warmup_start=self.windows.edges["warmup"],
                    horizon_days=configuration.get("training", {}).get("horizon_days", 7),
                    refit_weeks=configuration.get("training", {}).get("refit_weeks", 13),
                    failure_root=self.root / "integrity-failures",
                )
        for run in runs.values():
            run.diagnostics["portfolio"] = metrics.summary(
                run.simulation,
                run.stream.weeks,
                stage=Stage.PAPER,
                regimes=btc_regimes(self.store, end),
                market=run.market,
            )
            run.diagnostics["portfolio"]["stage"] = stage
        passed = all(run.measurements.invalid_weeks == 0 for run in runs.values())
        verdict = qualify(
            team,
            source_sha,
            runs[1.0].measurements,
            runs[2.0].measurements,
            stage=stage,
            integrity_ok=passed,
            provenance_ok=self.provenance_verified or self.synthetic,
            daily_2x=runs[2.0].simulation.daily_returns.to_numpy(),
            frozen_finalists=frozen_finalists,
            fresh=self.freshness_verified and not self.synthetic,
        )
        report = dict(
            classification="synthetic" if self.synthetic else "actual_executed",
            report_schema="top40-v9-development-feedback-v1",
            identity=identity,
            source_sha256=source_sha,
            configuration=configuration,
            qualification=verdict.as_dict(),
            status=verdict.status,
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
        private = self.root / "private-results" / identity
        private.mkdir(parents=True, exist_ok=True, mode=0o700)
        for cost, run in runs.items():
            run.stream.to_frame().to_parquet(private / f"books_{cost}.parquet", index=False)
            run.simulation.hourly_equity.to_csv(private / f"hourly_{cost}.csv")
            run.simulation.daily_returns.to_csv(private / f"daily_{cost}.csv")
            for name in ("fills", "events", "exposures", "funding"):
                getattr(run.simulation, name).to_parquet(
                    private / f"{name}_{cost}.parquet", index=False
                )
            atomic_json(private / f"account_{cost}.json", run.simulation.final_state.to_json())
        write_report(report, private / "report.html")
        return report

    def freeze_and_check(self, team, identity):
        if team not in POLICY.teams or implementation_identity() != self.implementation:
            raise ValueError("unknown team or changed implementation")
        lock = self.root / "frozen-locks" / (team + ".lock")
        lock.parent.mkdir(exist_ok=True, mode=0o700)
        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            receipt = self.root / "frozen" / (team + ".json")
            if receipt.exists():
                result = json.loads(receipt.read_text())
                expected = dict(
                    main=identity,
                    implementation=self.implementation,
                    policy=policy_sha256(),
                    data=self.store.id,
                    windows=self.windows.sha256,
                    runtime=self.runtime_identity,
                )
                if any(result.get(key) != value for key, value in expected.items()):
                    raise ValueError("frozen-check cache identity changed")
                return result
            return self._freeze_and_check(team, identity)

    def _freeze_and_check(self, team, identity):
        with self.team_lock(team):
            self.ledger.freeze(team, identity)
        with self.ledger.transaction() as db:
            row = self.ledger._team(db, team)
            prereg = json.loads(row["prereg"])
            main = json.loads(
                db.execute(
                    "SELECT result FROM configurations WHERE team=? AND identity=?",
                    (team, identity),
                ).fetchone()[0]
            )
        if "configuration" not in main:
            raise BudgetExceeded("a rejected main cannot enter frozen checks")
        configuration = main["configuration"]
        if main.get("status") != "development_pass":
            result = dict(
                main=identity,
                robustness_passed=False,
                robustness=[],
                ablations=[],
                integrity=[],
                source_sha256=main["source_sha256"],
                configuration=configuration,
                implementation=self.implementation,
                policy=policy_sha256(),
                data=self.store.id,
                windows=self.windows.sha256,
                runtime=self.runtime_identity,
                classification="synthetic" if self.synthetic else "actual_executed",
                immutable=True,
                withdrawal_reason="main_failed_development",
            )
            atomic_json(self.root / "frozen" / (team + ".json"), result)
            return result
        control_path = self.root / "control-audits" / (team + ".json")
        if not control_path.exists():
            raise BudgetExceeded("frozen active controls require an organizer audit")
        audit = json.loads(control_path.read_text())
        if (
            audit.get("binding")
            != {
                "main": identity,
                "source": main["source_sha256"],
                "configuration": digest(configuration),
                "preregistration": digest(prereg),
                "policy": policy_sha256(),
                "implementation": self.implementation,
            }
            or audit.get("result", {}).get("approved") is not True
            or audit["result"].get("findings")
        ):
            raise BudgetExceeded(
                "frozen active controls were not approved against this exact bundle"
            )
        if not self.synthetic:
            provider = audit.get("provider", {})
            controls = audit["result"].get("controls", [])
            expected = [rule["parameter"] for rule in prereg["robustness"] + prereg["ablations"]]
            if (
                audit.get("schema") != "top40-v9-active-controls-v1"
                or [control.get("parameter") for control in controls] != expected
                or any(not control.get("evidence") for control in controls)
                or provider.get("model") != "gpt-6.1-sol"
                or provider.get("effort") != "max"
                or provider.get("tools") != []
                or not provider.get("response_id")
            ):
                raise BudgetExceeded("frozen controls lack complete provider audit evidence")
        bundle = digest({"source": main["source_sha256"], "configuration": configuration})
        source = self.root / "bundles" / bundle / "strategy.py"
        variants = [_change(configuration, rule) for rule in prereg["robustness"]]
        if len({digest(value) for value in variants}) != 4:
            raise ValueError("duplicate robustness controls")
        reports = [
            self.evaluate(team, source, value, kind="robustness", automatic=True)
            for value in variants
        ]
        ablation_configs = [_change(configuration, rule) for rule in prereg["ablations"]]
        if len({digest(value) for value in [configuration, *variants, *ablation_configs]}) != 7:
            raise ValueError("diagnostic configurations must be six distinct changes from main")
        ablations = [
            self.evaluate(team, source, value, kind="ablation", automatic=True)
            for value in ablation_configs
        ]
        from .qualification import Qualification

        robust = all("qualification" in result for result in reports)
        if robust:
            robust = check_robustness(
                Qualification(**main["qualification"]),
                [Qualification(**result["qualification"]) for result in reports],
                configuration_identities=[result["identity"] for result in reports],
            )
        integrity = []
        if robust:
            with bind_windows(self.windows):
                for cost in (1.0, 2.0):
                    receipt_path = self.root / "integrity" / team / str(cost) / "receipt.json"
                    execution_identity = digest(
                        dict(
                            main=identity,
                            configuration=configuration,
                            source=main["source_sha256"],
                            implementation=self.implementation,
                            data=self.store.id,
                            windows=self.windows.sha256,
                            policy=policy_sha256(),
                            runtime=self.runtime_identity,
                            cost=cost,
                            require_confinement=not self.synthetic,
                        )
                    )
                    if receipt_path.exists():
                        receipt = json.loads(receipt_path.read_text())
                        if receipt.get("execution_identity") != execution_identity:
                            raise ValueError("integrity cache identity changed")
                    else:
                        receipt = verify_strategy(
                            source,
                            self.store,
                            worker=self.worker_for(team, configuration),
                            start=self.windows.edges["development"],
                            end=self.windows.edges["holdout"],
                            training_start=self.windows.edges["training"],
                            warmup_start=self.windows.edges["warmup"],
                            scratch=self.root / "integrity" / team / str(cost),
                            runtime_identity=self.runtime_identity,
                            require_confinement=not self.synthetic,
                            cost_multiplier=cost,
                        )
                        receipt["execution_identity"] = execution_identity
                        atomic_json(receipt_path, receipt)
                    integrity.append(receipt)
            robust = robust and all(receipt["passed"] for receipt in integrity)
        result = dict(
            main=identity,
            robustness_passed=robust,
            robustness=[value["identity"] for value in reports],
            ablations=[value["identity"] for value in ablations],
            integrity=integrity,
            source_sha256=main["source_sha256"],
            configuration=configuration,
            implementation=self.implementation,
            policy=policy_sha256(),
            data=self.store.id,
            windows=self.windows.sha256,
            runtime=self.runtime_identity,
            classification="synthetic" if self.synthetic else "actual_executed",
            immutable=True,
        )
        atomic_json(self.root / "frozen" / (team + ".json"), result)
        return result


def participant_feedback(report):
    """Allowlisted numeric aggregates only. Host traces, artifacts and observations stay private."""
    output = {key: report[key] for key in ("report_schema", "identity", "status")}
    if "qualification" in report:
        output["qualification"] = {
            key: round(value, 6) if isinstance(value, float) else value
            for key, value in report["qualification"].items()
            if key in ("status", "failures", "score", "drawdown", "confidence_lower")
        }
        output["scenarios"] = {}
        for cost, scenario in report["scenarios"].items():
            output["scenarios"][cost] = {
                key: round(value, 6) if isinstance(value, float) else value
                for key, value in scenario["measurements"].items()
            }
            output["scenarios"][cost]["folds"] = [
                {
                    key: round(value, 6) if isinstance(value, float) else value
                    for key, value in fold.items()
                }
                for fold in scenario["diagnostics"]["folds"]
            ]
    if report.get("report_schema") in (
        "top40-v11-inner-feedback-v1",
        "top40-v12-inner-feedback-v1",
    ):
        for key in ("period", "end_exclusive", "cost_scenarios", "evidence_class"):
            output[key] = report[key]
    return output
