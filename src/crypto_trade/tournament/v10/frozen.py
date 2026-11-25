"""V10 frozen controls and causal checks using the existing review and replay machinery."""

from __future__ import annotations

import json

import pandas as pd

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.control_audit import audit_controls
from crypto_trade.tournament.v9.platform import _change
from crypto_trade.tournament.v9.qualification import Qualification, check_robustness
from crypto_trade.tournament.v9.responses_review import review
from crypto_trade.tournament.v9.verification import verify_strategy

from .paths import exclusive, private_root
from .release import artifact
from .service import file_entry


def run_checks(service, team, identity, *, reviewer=review, verifier=verify_strategy):
    service.organizer._current()
    service.freeze(team, identity)
    root = private_root(service.root / "frozen" / team, synthetic=service.synthetic)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive(root / ".lock", synthetic=service.synthetic):
        main = service.result(team, identity)
        binding = dict(main=identity, release=service.organizer.release.identity)
        target = private_root(root / "checks.json", synthetic=service.synthetic)
        if target.exists():
            cached = json.loads(target.read_text())
            if cached["binding"] != binding or cached.get("result_identity") != digest(
                {key: value for key, value in cached.items() if key != "result_identity"}
            ):
                raise ValueError("frozen checks belong to another release or main")
            for entry in cached["artifacts"]:
                artifact(entry, synthetic=service.synthetic)
            for chosen in cached["diagnostics"]:
                service.result(team, chosen)
            return cached
        result = dict(
            schema="top40-v10-frozen-checks-v1",
            binding=binding,
            eligible_for_outer=False,
            diagnostics=[],
            artifacts=[],
            classification="synthetic" if service.synthetic else "actual_executed",
        )

        def publish():
            service.organizer._current()
            result["result_identity"] = digest(result)
            atomic_json(target, result)
            return result

        if main["status"] != "development_pass":
            result["withdrawal_reason"] = "main_failed_development"
            return publish()
        specification = service.ledger.registration(team)
        configuration = main["configuration"]
        source = service.organizer._path("bundles", main["bundle"], "strategy.py")
        try:
            changes = [
                _change(configuration, rule)
                for rule in specification["robustness"] + specification["ablations"]
            ]
            material = len({digest(value) for value in [configuration, *changes]}) == 7
        except (ValueError, KeyError, TypeError):
            material = False
        if not material:
            result["withdrawal_reason"] = "invalid_diagnostic_controls"
            return publish()
        audit = audit_controls(
            source,
            configuration,
            specification,
            dict(
                **binding,
                source=main["source_sha256"],
                configuration=digest(configuration),
                preregistration=digest(specification),
            ),
            service.root,
            team,
            reviewer=reviewer,
            schema="top40-v10-active-controls-v1",
            maximum_attempts=1,
        )
        result["artifacts"].append(file_entry(service.root / "control-audits" / (team + ".json")))
        if not audit["result"]["approved"]:
            result["withdrawal_reason"] = "active_controls_rejected"
            return publish()
        variants = []
        for kind, rules in (
            ("robustness", specification["robustness"]),
            ("ablation", specification["ablations"]),
        ):
            for rule in rules:
                report = service.evaluate(
                    team, source, _change(configuration, rule), kind=kind, automatic=True
                )
                result["diagnostics"].append(report["identity"])
                if kind == "robustness":
                    variants.append(report)
        robust = all("qualification" in report for report in variants) and check_robustness(
            Qualification(**main["qualification"]),
            [Qualification(**report["qualification"]) for report in variants],
            configuration_identities=[report["identity"] for report in variants],
        )
        integrity = []
        if robust:
            plan = service.organizer.release.plan
            for cost in (1.0, 2.0):
                receipt = root / (str(cost) + ".json")
                execution = dict(**binding, cost=cost)
                attempt = root / (str(cost) + "-attempt.json")
                if receipt.exists():
                    proof = json.loads(receipt.read_text())
                    if proof["execution"] != execution:
                        raise ValueError("integrity execution identity changed")
                else:
                    if attempt.exists():
                        raise ValueError("unfinished integrity execution requires reconciliation")
                    atomic_json(attempt, execution)
                    proof = verifier(
                        source,
                        service.organizer.store,
                        worker=service.worker_for(team, configuration),
                        start=plan.inner.bounds[0],
                        end=plan.inner.bounds[1],
                        training_start=plan.training.bounds[0],
                        warmup_start=plan.training.bounds[0] - pd.Timedelta(weeks=52),
                        horizon_days=plan.outcome_horizon_days,
                        scratch=root / ("integrity-" + str(cost)),
                        runtime_identity=service.organizer.release.implementation,
                        require_confinement=not service.synthetic,
                        cost_multiplier=cost,
                    )
                    proof["execution"] = execution
                    atomic_json(receipt, proof)
                integrity.append(proof["passed"])
                result["artifacts"].append(file_entry(receipt))
        result.update(
            robustness_passed=robust,
            integrity_passed=bool(integrity) and all(integrity),
            eligible_for_outer=robust and bool(integrity) and all(integrity),
        )
        return publish()
