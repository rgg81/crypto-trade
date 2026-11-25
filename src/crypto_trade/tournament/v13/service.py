"""Ticketed V13 research: measured economics and generalization precede every submission.

Only this organizer route produces admissible comparison receipts. Participants submit source
and frozen plans through their isolated host connection; they never receive this registry.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import time
from datetime import UTC, datetime

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.artifacts import digest, snapshot_bundle
from crypto_trade.tournament.v9.broker import cancellation
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.platform import validate_configuration
from crypto_trade.tournament.v9.source_review import review as source_review
from crypto_trade.tournament.v9.verification import verify_strategy

from .budgets import ResearchLedger
from .design import validate_design
from .evidence import (
    _read,
    _write_once,
    assess_evidence,
    commit_registration,
    run_comparison,
    run_review,
    validate_registration,
)
from .paths import private_root
from .qualification import (
    evaluate_numerical,
    implementation_identity,
    integrity_prefix_store,
    read_frame,
    verify_report,
)
from .runtime import ROOT, require_runtime

PRODUCED_METRICS = {"mean_net_return", "mean_downside_squared_return", "mean_concentration"}


class OrganizerService:
    def __init__(
        self,
        *,
        design,
        store,
        worker,
        root,
        classification,
        policy=None,
        release=None,
        stress_runner=None,
        reviewers=None,
        organizer_canary=False,
    ):
        require_runtime()
        if classification not in ("synthetic", "actual_executed"):
            raise ValueError("declare actual or synthetic execution")
        self.synthetic = classification == "synthetic"
        if not self.synthetic and reviewers is not None:
            raise ValueError("actual research requires the fixed metered V13 review producer")
        self.design = validate_design(design, require_frozen=not self.synthetic)
        if (self.design["data"]["evidence_class"] == "synthetic") != self.synthetic:
            raise ValueError("research classification differs from the V13 data evidence class")
        if store.id != self.design["data"]["identity"]:
            raise ValueError("research store differs from the V13 frozen data generation")
        if not self.synthetic and (worker.sandbox != "bwrap" or worker.sdk_package != "t13sdk"):
            raise ValueError("actual V13 research requires its own isolated t13sdk worker")
        self.root = private_root(root, synthetic=self.synthetic)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if policy is None:
            from .policy import engine_policy

            policy = engine_policy(self.design)
        self.store, self.worker, self.policy = store, worker, policy
        self.classification, self.release = classification, release
        self.stress_runner, self.reviewers = stress_runner, reviewers or {}
        self.implementation = implementation_identity(worker=worker, policy=policy)
        self.context = dict(
            design=digest(self.design),
            data=store.id,
            implementation=self.implementation,
            classification=classification,
        )
        self.ledger = ResearchLedger(
            self.root / "ledger",
            design=self.design,
            binding=self.context,
            synthetic=self.synthetic,
            organizer_canary=organizer_canary,
        )

    def _current(self):
        require_runtime()
        if (
            implementation_identity(worker=self.worker, policy=self.policy) != self.implementation
            or digest(self.design) != self.context["design"]
            or self.store.id != self.context["data"]
        ):
            raise ValueError("frozen V13 research implementation, design or data changed")

    def admit(self, team, number, *, authorization=None, start_clock=True):
        """Admit a selected team after current readiness proof and user launch authority."""
        self._current()
        if (
            team not in self.ledger.teams
            or type(number) is not int
            or not 1 <= number <= self.ledger.limits.rounds
        ):
            raise ValueError("unknown selected V13 team or round")
        relative = f"admissions/{team}/{number}-request.json"
        request = dict(
            schema="top40-v13-admission-request-v1",
            binding=self.context,
            team=team,
            round=number,
            exact_user_request_at=None,
            first_request_observed_at=datetime.now(UTC).isoformat(),
        )
        if not (self.root / relative).exists():
            _write_once(self.root, relative, request)
        else:
            request, _ = _read(self.root, relative)
            if request["binding"] != self.context:
                raise ValueError("original admission request binding changed")
        if not self.synthetic:
            if self.release is None or authorization is None:
                raise PermissionError(
                    "actual admission requires fresh selected-team readiness and launch authority"
                )
            from .release import require_admission

            require_admission(self.release, authorization, team=team, binding=self.context)
            self.record_exposure(
                operation_id=f"training:{team}:r{number}",
                actor=f"{team}/round-{number}",
                purpose="training_access",
                period=self.design["calendar"]["training"],
                source_evidence=digest(request),
            )
        self.ledger.prepare_round(team, number)
        if type(start_clock) is not bool:
            raise ValueError("declare whether actual provider admission starts the active clock")
        if start_clock:
            self.ledger.start(team, number)
        receipt = f"admissions/{team}/{number}.json"
        if (self.root / receipt).exists():
            return _read(self.root, receipt)[0]
        result = dict(
            schema="top40-v13-admission-v1",
            binding=self.context,
            team=team,
            round=number,
            requested_at=request["first_request_observed_at"],
            prepared_at=datetime.now(UTC).isoformat(),
            admitted_at=datetime.now(UTC).isoformat() if start_clock else None,
            synthetic=self.synthetic,
            active_clock_started=start_clock,
            provider_conversation_started=False,
        )
        _write_once(self.root, receipt, result)
        return result

    def _snapshot(self, source, configuration):
        configuration = json.loads(
            json.dumps(validate_configuration(configuration), allow_nan=False)
        )
        _, path = snapshot_bundle(
            source, private_root(self.root / "bundles", synthetic=self.synthetic), configuration
        )
        source_id = hashlib.sha256(path.read_bytes()).hexdigest()
        exposed = frozenset(
            self.store.exposed_symbols(
                pd.Timestamp(self.design["calendar"]["development"]["start"])
                - pd.Timedelta(hours=1)
            )
        )
        findings = source_review(
            path.read_text(), sdk_package=self.worker.sdk_package, asset_names=exposed
        )
        findings += source_review("PARAMETERS = " + repr(configuration), asset_names=exposed)
        if findings:
            raise ValueError("source failed organizer structural review")
        return dict(
            source=path,
            configuration=configuration,
            source_identity=source_id,
            configuration_identity=digest(configuration),
        )

    def _identity(self, team, bundle):
        return digest(
            dict(
                schema="top40-v13-replay-v1",
                team=team,
                **self.context,
                source=bundle["source_identity"],
                configuration=bundle["configuration_identity"],
            )
        )

    def _binding(self, bundle):
        return self.context | dict(
            source=bundle["source_identity"], configuration=bundle["configuration_identity"]
        )

    def preregister(self, team, number, registration):
        self._current()
        self.ledger.check_active(team, number)
        registration = validate_registration(registration)
        identity = digest(registration)
        relative = f"preregistrations/{team}/{number}/{identity}.json"
        record = dict(
            schema="top40-v13-hypothesis-registration-v1",
            binding=self.context,
            team=team,
            round=number,
            registration=registration,
            recorded_at=datetime.now(UTC).isoformat(),
            feedback_opened=False,
        )
        if not (self.root / relative).exists():
            _write_once(self.root, relative, record)
        else:
            old, _ = _read(self.root, relative)
            if old["binding"] != self.context or old["registration"] != registration:
                raise ValueError("original hypothesis registration changed")
        return dict(registered=True, registration=identity, feedback_opened=False)

    def _cancellation(self, team, number):
        with self.ledger.transaction() as db:
            row = self.ledger._row(db, team, number)
            self.ledger._research(db, row)
            remaining = min(
                self.ledger.limits.active_seconds - self.ledger._seconds(db, team),
                self.ledger.limits.round_seconds - self.ledger._round_seconds(db, row),
            )
        deadline, next_poll = time.monotonic() + max(0, remaining), 0.0

        def check(*, force=False):
            nonlocal next_poll
            now = time.monotonic()
            if now >= deadline:
                error = BudgetExceeded("the original cumulative research deadline expired")
                error.deadline_expired = True
                raise error
            if force or now >= next_poll:
                self.ledger.check_active(team, number)
                next_poll = now + 1.0

        check.deadline = deadline
        return check

    def _replay(self, team, number, bundle, kind):
        self._current()
        identity = self._identity(team, bundle)
        ticket = self.ledger.begin_configuration(team, number, identity, kind)
        directory = self.root / "numerical" / team / identity
        if ticket["status"] in ("complete", "cached"):
            path = self.numerical_report_path(team, identity)
            result = verify_report(path, binding=self._binding(bundle))
            if digest(result) != ticket["result_sha256"]:
                raise ValueError("cached V13 research ticket differs from its retained result")
            return path.parent, result
        if ticket.get("attempt") == 1:
            directory = directory / "replay-1"
        try:
            check = self._cancellation(team, number)
            check(force=True)
            with cancellation(check):
                report = evaluate_numerical(
                    bundle["source"],
                    self.store,
                    design=self.design,
                    worker=dataclasses.replace(self.worker, configuration=bundle["configuration"]),
                    root=directory,
                    configuration=bundle["configuration"],
                    classification=self.classification,
                    phase="development",
                    policy=self.policy,
                    stress_runner=self.stress_runner,
                )
            check(force=True)
            if report["binding"] != self._binding(bundle):
                raise ValueError("executed replay differs from the committed V13 configuration")
            self.publish_numerical(team, identity, directory / "report.json", report)
            self.ledger.finish_configuration(
                team, number, identity, status="complete", result_sha256=digest(report)
            )
            return directory, report
        except BaseException as error:
            if isinstance(error, BudgetExceeded):
                error.ticket_identity = identity
            self.ledger.finish_configuration(team, number, identity, status="failed")
            raise

    def publish_numerical(self, team, identity, path, report):
        path = private_root(path, synthetic=self.synthetic)
        verified = verify_report(path, binding=report["binding"])
        if verified != report or any(
            report["binding"].get(k) != v for k, v in self.context.items()
        ):
            raise ValueError("publication cannot change the original V13 numerical execution")
        expected = digest(dict(schema="top40-v13-replay-v1", team=team, **report["binding"]))
        if expected != identity:
            raise ValueError("numerical publication differs from its original ticket identity")
        record = dict(
            schema="top40-v13-numerical-publication-v1",
            identity=identity,
            binding=report["binding"],
            path=str(path.relative_to(self.root)),
            sha256=digest(report),
        )
        relative = f"numerical-index/{team}/{identity}.json"
        if (self.root / relative).exists():
            if _read(self.root, relative)[0] != record:
                raise ValueError("recovery cannot replace already published numerical evidence")
        else:
            _write_once(self.root, relative, record)

    def numerical_report_path(self, team, identity):
        record, _ = _read(self.root, f"numerical-index/{team}/{identity}.json")
        path = private_root(self.root / record["path"], synthetic=self.synthetic)
        report = verify_report(path, binding=record["binding"])
        if (
            record.get("schema") != "top40-v13-numerical-publication-v1"
            or record["identity"] != identity
            or digest(report) != record["sha256"]
            or any(report["binding"].get(k) != v for k, v in self.context.items())
            or digest(dict(schema="top40-v13-replay-v1", team=team, **report["binding"]))
            != identity
        ):
            raise ValueError("the original numerical publication changed")
        return path

    def evaluate(
        self, team, number, source, configuration, registration, *, comparators, robustness
    ):
        try:
            return self._evaluate(
                team,
                number,
                source,
                configuration,
                registration,
                comparators=comparators,
                robustness=robustness,
            )
        except BudgetExceeded as error:
            if (
                getattr(error, "deadline_expired", False)
                or str(error) == "research is closed, stopped or exhausted"
            ) and self.ledger.clock_exhausted(team, number):
                error.deadline_expired = True
                self.ledger.finish_budget_attempt(team, number, error)
            raise

    def _evaluate(
        self, team, number, source, configuration, registration, *, comparators, robustness
    ):
        """Run the complete predeclared package before returning any performance feedback."""
        self._current()
        self.ledger.check_active(team, number)
        registration = validate_registration(registration)
        self.preregister(team, number, registration)
        if self.design["evidence_policy"] is None:
            raise ValueError(
                "freeze calibrated organizer evidence settings before research feedback"
            )
        tests = {
            test["id"]: (component, test)
            for component in registration["components"]
            for test in component["tests"]
        }
        if type(comparators) is not dict or set(comparators) != set(tests):
            raise ValueError("provide the exact predeclared executable comparator bundles")
        for component, test in tests.values():
            if (
                component["prediction"]["metric"] not in PRODUCED_METRICS
                or component["prediction"]["outcome_horizon_hours"] != 24
                or component["prediction"]["minimum_information_lag_hours"] != 0
                or test["risk_metric"] not in ("return_volatility", "gross_exposure")
            ):
                raise ValueError(
                    "no qualified executable producer for the declared component endpoint or timing"
                )
        if type(robustness) is not list or len(robustness) != 4:
            raise ValueError("freeze four material parameter variants before the main replay")
        main = self._snapshot(source, configuration)
        binding = self._binding(main)
        main_id = self._identity(team, main)
        registry = self.root / "evidence" / team / main_id
        commit_registration(
            registration, registry, binding=binding, policy=self.design["evidence_policy"]
        )
        entries = {main_id: ("main", main)}
        controls = {}
        for identity, specification in comparators.items():
            if type(specification) is not dict or set(specification) != {"source", "configuration"}:
                raise ValueError(
                    "each comparator requires its frozen executable source and configuration"
                )
            bundle = self._snapshot(**specification)
            component, test = tests[identity]
            if test["control"] != {
                "source": bundle["source_identity"],
                "configuration": bundle["configuration_identity"],
            }:
                raise ValueError("actual comparator differs from the preregistered control bundle")
            replay_id = self._identity(team, bundle)
            if replay_id == main_id:
                raise ValueError("the main cannot supply its own component comparison")
            if replay_id in entries and entries[replay_id][0] != test["kind"]:
                raise ValueError(
                    "distinct diagnostic constructions cannot share an executable identity"
                )
            entries[replay_id] = (test["kind"], bundle)
            controls[identity] = replay_id
        variant_ids = []
        for specification in robustness:
            if type(specification) is not dict or set(specification) != {"source", "configuration"}:
                raise ValueError(
                    "each parameter variant requires its frozen source and configuration"
                )
            bundle = self._snapshot(**specification)
            identity = self._identity(team, bundle)
            if bundle["source_identity"] != main["source_identity"] or identity in entries:
                raise ValueError(
                    "four parameter variants must share source and be material and distinct"
                )
            entries[identity] = ("robustness", bundle)
            variant_ids.append(identity)
        specification = dict(
            registration=digest(registration),
            configurations=[
                dict(identity=identity, kind=kind) for identity, (kind, _) in entries.items()
            ],
        )
        relative = f"assessments/{team}/{number}/{main_id}.json"
        if (self.root / relative).exists():
            existing, actual = _read(self.root, relative)
            if actual != self.ledger.assessment_identity(team, number, main_id) or existing[
                "diagnostic_plan"
            ] != digest(specification):
                raise ValueError("an evaluated main cannot change its original diagnostic plan")
            self._verify_assessment(existing)
            self._feedback_exposure(existing)
            self.ledger.check_active(team, number)
            return existing
        plan = self.ledger.register_plan(team, number, specification)
        results = {
            identity: self._replay(team, number, bundle, kind)
            for identity, (kind, bundle) in entries.items()
        }
        frame_cache = {}
        for identity, (component, test) in tests.items():
            if (registry / f"comparisons/{identity}-receipt.json").exists():
                continue
            run_comparison(
                registry,
                identity,
                lambda committed, component=component, test=test: self._component_measurements(
                    committed,
                    component,
                    test,
                    binding,
                    results[main_id],
                    results[controls[test["id"]]],
                    cache=frame_cache,
                ),
                binding=binding,
            )
        reviewers = self.reviewers
        if not self.synthetic and not reviewers:
            from .review import reviewers_for

            reviewers = reviewers_for(
                self,
                team=team,
                number=number,
                binding=binding,
                registry=registry,
                main=main,
                comparators={identity: entries[replay][1] for identity, replay in controls.items()},
            )
        reviewed = []
        for kind, reviewer in reviewers.items():
            if kind not in ("economic", "controls"):
                raise ValueError("unknown independent evidence reviewer")
            if not (registry / f"reviews/{kind}-receipt.json").exists():
                run_review(registry, kind, reviewer, binding=binding)
            reviewed.append(kind)
        package = dict(
            schema="top40-v13-evidence-package-v1",
            binding=binding,
            registration=digest(registration),
            comparisons=list(tests),
            reviews=reviewed,
        )
        mechanism = assess_evidence(
            registration,
            package,
            binding=binding | dict(registry=str(registry), policy=self.design["evidence_policy"]),
        )
        numerical = results[main_id][1]["numerical_status"] == "passed"
        variants = {identity: results[identity][1]["numerical_status"] for identity in variant_ids}
        prior_gates = (
            numerical
            and all(status == "passed" for status in variants.values())
            and mechanism["eligibility"]
        )
        integrity = (
            self._candidate_integrity(team, number, main, binding)
            if prior_gates
            else dict(status="not_run", reason="earlier economic or numerical gate did not pass")
        )
        eligible = prior_gates and integrity["status"] == "passed"
        report = dict(
            schema="top40-v13-research-assessment-v1",
            binding=binding,
            team=team,
            round=number,
            identity=main_id,
            diagnostic_plan=plan,
            package=package,
            mechanism=mechanism,
            integrity=integrity,
            main_numerical=results[main_id][1]["identity"],
            numerical_reports={
                identity: dict(
                    path=str((directory / "report.json").relative_to(self.root)),
                    binding=numerical["binding"],
                    sha256=digest(numerical),
                )
                for identity, (directory, numerical) in results.items()
            },
            robustness=variants,
            numerical_status="passed" if numerical else "failed",
            eligible_for_outer=eligible,
            performance_evidence="synthetic" if self.synthetic else "adaptive_research",
            all_distinct_configurations_counted=True,
            statistical_eligibility=False,
            launch_authority=False,
        )
        if not (self.root / relative).exists():
            _write_once(self.root, relative, report)
        elif _read(self.root, relative)[0] != report:
            raise ValueError("original candidate assessment cannot change after feedback")
        self.ledger.retain_assessment(team, number, main_id, digest(report))
        self.ledger.complete_plan(team, number, plan)
        self._feedback_exposure(report)
        self.ledger.check_active(team, number)
        return report

    def record_exposure(self, **event):
        if self.synthetic:
            return None
        from .exposure import record
        from .release import load_release

        release = load_release(self.release)
        return record(
            release.root / "exposure",
            prefix=release.artifacts["exposures"],
            binding=self.context,
            synthetic=False,
            **event,
        )

    def _feedback_exposure(self, report):
        return self.record_exposure(
            operation_id=f"development:{report['team']}:r{report['round']}:{report['identity']}",
            actor=f"{report['team']}/round-{report['round']}",
            purpose="development_feedback",
            period=self.design["calendar"]["development"],
            source_evidence=digest(report),
        )

    def _candidate_integrity(self, team, number, main, binding):
        from .recovery import (
            integrity_paths,
            operation_failed,
            operation_replay,
            operation_started,
            publish_integrity,
            verify_integrity_receipt,
        )

        identity = self._identity(team, main)
        directory = private_root(
            self.root / "integrity" / team / identity, synthetic=self.synthetic
        )
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        check = self._cancellation(team, number)
        check(force=True)
        prefix = integrity_prefix_store(
            self.store,
            start=pd.Timestamp(self.design["evaluation"]["folds"][0]["start"]),
            end=pd.Timestamp(self.design["calendar"]["development"]["end"]),
            root=self.root / "integrity-prefix-cache"
            if self.synthetic
            else ROOT / "data/top40v13/integrity-prefix-cache",
            classification=self.classification,
        )
        check(force=True)
        receipts = []
        for cost in map(float, self.design["execution"]["cost_multipliers"]):
            paths = integrity_paths(self, team, identity, cost)
            operation = dict(
                kind="integrity", team=team, round=number, identity=identity, cost_multiplier=cost
            )
            if paths["receipt"].exists():
                receipt = verify_integrity_receipt(
                    self, paths["receipt"], binding=binding, cost=cost
                )
            else:
                if paths["admission"].exists():
                    if not paths["grant"].exists():
                        raise BudgetExceeded(
                            "original integrity attempt requires canonical recovery"
                        )
                    original = paths
                    paths = integrity_paths(self, team, identity, cost, replay=True)
                    operation_replay(
                        self,
                        original["grant"],
                        original["admission"],
                        binding=binding,
                        operation=operation,
                        output=paths["output"],
                    )
                if paths["admission"].exists():
                    raise BudgetExceeded(
                        "original integrity replay requires publication or remains interrupted"
                    )
                paths["admission"].parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                operation_started(
                    self,
                    paths["admission"],
                    binding=binding,
                    operation=operation,
                    source=main["source"],
                    output=paths["output"],
                    deadline=check.deadline,
                )
                try:
                    check(force=True)
                    with cancellation(check):
                        proof = verify_strategy(
                            main["source"],
                            self.store,
                            worker=dataclasses.replace(
                                self.worker, configuration=main["configuration"]
                            ),
                            start=pd.Timestamp(self.design["evaluation"]["folds"][0]["start"]),
                            end=pd.Timestamp(self.design["calendar"]["development"]["end"]),
                            training_start=pd.Timestamp(
                                self.design["calendar"]["training"]["start"]
                            ),
                            warmup_start=pd.Timestamp(self.design["data"]["coverage"]["start"]),
                            scratch=paths["output"],
                            runtime_identity=self.implementation,
                            require_confinement=not self.synthetic,
                            cost_multiplier=cost,
                            horizon_days=self.design["calendar"]["label_horizon_days"],
                            policy=self.policy,
                            config=EngineConfig(**self.design["execution"]["engine_config"]),
                            refit_weeks=self.design["execution"]["refit_weeks"],
                            prefix_store=prefix,
                        )
                    completed = time.monotonic()
                    raw = dict(
                        schema="top40-v13-candidate-integrity-v1",
                        binding=binding,
                        cost_multiplier=cost,
                        proof=proof,
                        classification=self.classification,
                        completed_monotonic=completed,
                        deadline_monotonic=check.deadline,
                        completed_within_deadline=completed < check.deadline,
                    )
                    _write_once(paths["result"].parent, paths["result"].name, raw)
                    check(force=True)
                    receipt = publish_integrity(self, paths, binding=binding, cost=cost)
                except BaseException as error:
                    operation_failed(paths["failure"], admission=paths["admission"], error=error)
                    raise
            receipts.append(
                dict(
                    path=str(paths["receipt"].relative_to(self.root)),
                    sha256=digest(receipt),
                    passed=receipt["proof"]["passed"] and receipt["completed_within_deadline"],
                    proof_passed=receipt["proof"]["passed"],
                    completed_within_deadline=receipt["completed_within_deadline"],
                )
            )
        self._current()
        return dict(
            status=(
                "failed"
                if not all(receipt["proof_passed"] for receipt in receipts)
                else "passed"
                if all(receipt["completed_within_deadline"] for receipt in receipts)
                else "not_run"
            ),
            actual_candidate=True,
            costs=receipts,
            source=binding["source"],
            configuration=binding["configuration"],
            data=binding["data"],
            implementation=binding["implementation"],
        )

    def _verify_assessment(self, report):
        for key, value in self.context.items():
            if report["binding"].get(key) != value:
                raise ValueError("assessment differs from the original research execution")
        for identity, entry in report["numerical_reports"].items():
            path = private_root(self.root / entry["path"], synthetic=self.synthetic)
            numerical = verify_report(path, binding=entry["binding"])
            if digest(numerical) != entry["sha256"]:
                raise ValueError("a published mandatory numerical result changed")
            if (identity == report["identity"] or identity in report["robustness"]) and (
                numerical["numerical_status"] != "passed" and report["eligible_for_outer"]
            ):
                raise ValueError("a failed numerical result cannot acquire submission eligibility")
        registry = self.root / "evidence" / report["team"] / report["identity"]
        registration = _read(registry, "registration.json")[0]["registration"]
        current = assess_evidence(
            registration,
            report["package"],
            binding=report["binding"]
            | dict(registry=str(registry), policy=self.design["evidence_policy"]),
        )
        if current != report["mechanism"]:
            raise ValueError("published economic evidence or its review changed")
        integrity = report["integrity"]
        if report["eligible_for_outer"] and integrity["status"] != "passed":
            raise ValueError("missing actual candidate integrity cannot confer outer eligibility")
        for entry in integrity.get("costs", []):
            value, actual = _read(self.root, entry["path"])
            if actual != entry["sha256"] or value["binding"] != report["binding"]:
                raise ValueError("actual candidate integrity evidence changed after publication")
            from .recovery import verify_integrity_receipt

            verify_integrity_receipt(
                self,
                self.root / entry["path"],
                binding=report["binding"],
                cost=value["cost_multiplier"],
            )
            if report["eligible_for_outer"] and (
                not value["proof"]["passed"] or not value["completed_within_deadline"]
            ):
                raise ValueError("failed or late integrity evidence cannot acquire eligibility")

    @staticmethod
    def _component_measurements(
        registration, component, test, binding, main, control, *, cache=None
    ):
        cache = {} if cache is None else cache

        def frames(execution):
            directory, report = execution
            key = (
                str(directory),
                test["cost_multiplier"],
                test["period"]["start"],
                test["period"]["end"],
            )
            if key in cache:
                return cache[key]
            verified = ("verified", str(directory), report["identity"])
            if verified not in cache:
                verify_report(directory / "report.json", binding=report["binding"])
                cache[verified] = True
            name = next(
                name
                for name, scenario in report["scenarios"].items()
                if scenario["cost_multiplier"] == test["cost_multiplier"]
            )
            cost = directory / name
            daily = read_frame(cost, "daily_returns", index_col=0, parse_dates=True).iloc[:, 0]
            daily.index = pd.to_datetime(daily.index, utc=True)
            start, end = pd.Timestamp(test["period"]["start"]), pd.Timestamp(test["period"]["end"])
            expected = pd.date_range(start, end, inclusive="left", freq="D")
            daily = daily.loc[(daily.index >= start) & (daily.index < end)]
            if not daily.index.equals(expected):
                raise ValueError("comparison is missing a predeclared realized daily outcome")
            exposures = read_frame(cost, "exposures", index_col=0)
            exposures["time"] = pd.to_datetime(exposures["time"], utc=True)
            weights = exposures.assign(absolute=exposures.weight.abs()).groupby("time").absolute
            hours = pd.date_range(start, end, inclusive="right", freq="h")
            gross = weights.sum().reindex(hours, fill_value=0)
            largest = weights.max().reindex(hours, fill_value=0)
            concentration = (largest / gross.replace(0, np.nan)).fillna(0)
            # Closing marks belong to the outcome interval whose left edge precedes them.
            concentration.index -= pd.Timedelta(hours=1)
            concentration = concentration.resample("D").mean().reindex(expected)
            books = read_frame(cost, "books", index_col=0)
            decisions = pd.DatetimeIndex(
                pd.to_datetime(books.decision_time.unique(), utc=True)
            ).sort_values()
            cache[key] = (daily, gross, concentration, decisions)
            return cache[key]

        main_daily, main_gross, main_concentration, main_decisions = frames(main)
        control_daily, control_gross, control_concentration, control_decisions = frames(control)
        if test["risk_metric"] == "return_volatility":
            main_risk, control_risk = (
                float(main_daily.std(ddof=1)),
                float(control_daily.std(ddof=1)),
            )
        else:
            main_risk, control_risk = float(main_gross.mean()), float(control_gross.mean())
        observations = []
        for stamp in main_daily.index:
            latest = []
            for decisions in (main_decisions, control_decisions):
                visible = decisions[decisions <= stamp]
                if not len(visible):
                    raise ValueError("no committed causal decision precedes the component outcome")
                latest.append(visible[-1])
            decision = max(latest)
            metric = component["prediction"]["metric"]
            if metric == "mean_net_return":
                main_value, control_value = (
                    float(main_daily.loc[stamp]),
                    float(control_daily.loc[stamp]),
                )
            elif metric == "mean_downside_squared_return":
                main_value = min(float(main_daily.loc[stamp]), 0.0) ** 2
                control_value = min(float(control_daily.loc[stamp]), 0.0) ** 2
            else:
                main_value, control_value = (
                    float(main_concentration.loc[stamp]),
                    float(control_concentration.loc[stamp]),
                )
            observations.append(
                dict(
                    main=main_value,
                    control=control_value,
                    main_risk=main_risk,
                    control_risk=control_risk,
                    information_at=decision.isoformat(),
                    decision_at=decision.isoformat(),
                    outcome_start=stamp.isoformat(),
                    outcome_end=(stamp + pd.Timedelta(days=1)).isoformat(),
                )
            )
        return dict(
            schema="top40-v13-component-comparison-v1",
            binding=binding,
            registration=digest(registration),
            comparison=test["id"],
            metric=component["prediction"]["metric"],
            risk_metric=test["risk_metric"],
            stage=test["stage"],
            period=test["period"],
            cost_multiplier=test["cost_multiplier"],
            main_source=binding["source"],
            main_configuration=binding["configuration"],
            control_source=test["control"]["source"],
            control_configuration=test["control"]["configuration"],
            observations=observations,
        )

    def freeze(self, team, number, identity):
        self._current()
        report, actual = _read(self.root, f"assessments/{team}/{number}/{identity}.json")
        if actual != self.ledger.assessment_identity(team, number, identity):
            raise ValueError("organizer assessment changed after publication")
        self._verify_assessment(report)
        if report["team"] != team or report["round"] != number or not report["eligible_for_outer"]:
            raise BudgetExceeded(
                "complete economic, generalization and stress evidence is required to submit"
            )
        self.ledger.freeze_main(team, number, identity)
        return dict(frozen=True, eligible_for_outer=True, identity=identity, launch_authority=False)
