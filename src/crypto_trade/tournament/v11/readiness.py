"""Verify original V11 execution evidence; status never runs qualification or activates work."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import jail
from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.native_qualification import (
    QualificationError,
    native_proof,
    provider_proof,
)
from crypto_trade.tournament.v9.snapshot import verify_generation
from crypto_trade.tournament.v9.store import OI_ARRAYS, CausalStore, GenerationError

from .export import verify_kit
from .paths import private_root
from .plan import utc
from .policy import DATA_FEATURES
from .release import GATES, artifact


def binding(release):
    return dict(
        release=release.identity,
        implementation=release.implementation,
        policy=release.policy,
        plan=release.plan.identity,
    )


def executions(receipt, release):
    entries = receipt.get("executions")
    if not isinstance(entries, list) or not entries:
        raise ValueError("original completed execution records are required")
    for entry in entries:
        record = json.loads(artifact(entry, synthetic=release.synthetic).read_text())
        if (
            record.get("schema") != "top40-v11-execution-v1"
            or any(record.get(k) != v for k, v in binding(release).items())
            or record.get("classification") != "actual_executed"
            or type(record.get("exit_code")) is not int
            or record["exit_code"] != 0
            or not isinstance(record.get("argv"), list)
            or not record["argv"]
            or not all(isinstance(word, str) for word in record["argv"])
            or not utc(record["started_at"])
            <= utc(record["completed_at"])
            <= pd.Timestamp.now(tz="UTC")
        ):
            raise ValueError("execution did not complete under this exact V11 release")
        for name in ("stdout", "stderr"):
            artifact(record[name], synthetic=release.synthetic)


def gate(name, receipt, release):
    def read(entry):
        return json.loads(artifact(entry, synthetic=release.synthetic).read_text())

    if name == "data-provenance":
        generation = artifact(release.artifacts["generation"], synthetic=release.synthetic).parent
        verify_generation(generation, expected_id=release.plan.data_sha256)
        verify_kit(
            artifact(release.artifacts["kit"], synthetic=release.synthetic).parent,
            expected_policy=release.policy,
            synthetic=release.synthetic,
        )
        store = CausalStore.open(generation, verify=False, expected_id=release.plan.data_sha256)
        release.plan.require_coverage(store.manifest)
        if any(not np.isnan(store.raw_array(name)).all() for name in OI_ARRAYS):
            raise ValueError("V11 fixed data scope requires unavailable open interest")
        proof = read(receipt["data_proof"])
        required = {
            "availability",
            "membership",
            "funding",
            "lineage",
            "training_boundary",
            "outer_boundary",
            "final_boundary",
            "exposure_completeness",
            "calibration",
        }
        if (
            proof.get("schema") != "top40-v11-data-qualification-v1"
            or proof.get("data_features") != list(DATA_FEATURES)
            or proof.get("open_interest") != "not_collected"
            or any(proof.get(k) != v for k, v in binding(release).items())
            or any(proof.get("checks", {}).get(key) is not True for key in required)
            or not proof.get("original_artifacts")
        ):
            raise ValueError("complete current data, exposure and calibration evidence required")
        for entry in proof["original_artifacts"]:
            artifact(entry, synthetic=release.synthetic)
    elif name == "runtime-pin":
        for team in release.roster.assigned:
            release.roster.require_transport(team)
        pin = read(release.artifacts["toolchain"])
        if (
            pin.get("schema") != "top40-v11-toolchain-v1"
            or pin.get("model") != "gpt-6.1-sol"
            or pin.get("reasoning_effort") != "max"
            or pin.get("cpu_ids") != [18]
            or pin.get("numeric_threads") != 1
            or not pin.get("tool_inventory_sha256")
            or not pin.get("lock_sha256")
        ):
            raise ValueError("current V11 runtime pin and resource profile required")
        import hashlib

        from .policy import ROOT

        if pin["lock_sha256"] != hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest():
            raise ValueError("runtime dependency lock changed")
        for entry in pin["files"]:
            artifact(entry, synthetic=release.synthetic)
        records = read(receipt["provider_records"])
        provider_proof(records, compact=False)
    elif name == "isolation":
        proofs = receipt["native_proofs"]
        if {proof["phase"] for proof in proofs} != {"fresh", "resume", "compact"}:
            raise ValueError("fresh, resumed and compacted native isolation evidence required")
        for proof in proofs:
            required = {
                "repository",
                "git_history",
                "credentials",
                "other_team",
                "sealed_data",
                "host_skills",
                "host_memory",
                "network_relay",
                "network_external",
                *{
                    "read_only:" + path
                    for path in (
                        jail.JAIL_KIT,
                        jail.JAIL_DATA + "/training",
                        jail.JAIL_CLOCK,
                        jail.JAIL_CFG,
                    )
                },
                "feedback_budget",
                "feedback_denied_operation",
            }
            values = read(proof["artifact"])
            if not required <= set(values["expected_checks"]):
                raise ValueError("native isolation proof omits a protected boundary")
            native_proof(**values)
    elif name == "rehearsal":
        proof = read(receipt["lifecycle"])
        required = (
            "complete_lifecycle",
            "real_model_transport",
            "actual_process_exit_codes",
            "shared_budget",
            "unknown_usage_preserved",
            "exact_resume",
            "sealed_data_refused",
        )
        if (
            proof.get("schema") != "top40-v11-lifecycle-v1"
            or any(proof.get(k) != v for k, v in binding(release).items())
            or any(proof.get(key) is not True for key in required)
            or not proof.get("raw_artifacts")
        ):
            raise ValueError("complete native V11 lifecycle evidence required")
        for entry in proof["raw_artifacts"]:
            artifact(entry, synthetic=release.synthetic)
    elif name == "launch-path":
        proof = read(receipt["timings"])
        if (
            proof.get("schema") != "top40-v11-launch-timings-v1"
            or proof.get("cpu_ids") != [18]
            or proof.get("numeric_threads") != 1
            or proof.get("synthetic") is not False
            or any(proof.get(k) != v for k, v in binding(release).items())
        ):
            raise ValueError("actual one-CPU V11 launch rehearsal timings required")
        values = proof["prepared"]
        requested, admitted, heartbeat = (
            utc(values[key]) for key in ("launch_requested_at", "admitted_at", "heartbeat_at")
        )
        if not requested <= admitted <= heartbeat or (heartbeat - requested).total_seconds() > 900:
            raise ValueError("prepared admission/heartbeat target missed")
        artifact(values["admission"], synthetic=release.synthetic)
        if utc(proof["edition_requested_at"]) > utc(proof["ready_at"]):
            raise ValueError("preparation clock cannot be reset")
    elif name == "paper-route":
        proof = read(receipt["paper_route"])
        expected = read(release.artifacts["paper_route"])
        required = (
            "retained_history_rebuild",
            "causal_notice_availability",
            "append_invariance",
            "isolated_worker",
            "durable_publication",
            "hour_boundary_publication",
            "held_symbol_coverage",
            "restart_recovery",
            "deterministic_replay",
            "service_cycle",
        )
        if (
            proof.get("schema") != "top40-v11-paper-route-proof-v1"
            or proof.get("route") != digest(expected)
            or any(proof.get(k) != v for k, v in binding(release).items())
            or any(proof.get("checks", {}).get(key) is not True for key in required)
            or not proof.get("raw_artifacts")
        ):
            raise ValueError("the actual candidate-independent paper route must be rehearsed")
        for entry in proof["raw_artifacts"]:
            artifact(entry, synthetic=release.synthetic)
    elif name == "independent-review":
        review = read(receipt["review"])
        if (
            review.get("schema") != "top40-v11-independent-review-v1"
            or any(review.get(k) != v for k, v in binding(release).items())
            or review.get("model") != "gpt-6.1-sol"
            or review.get("reasoning_effort") != "max"
            or review.get("unresolved_findings") != []
            or not review.get("reviewer_identity")
        ):
            raise ValueError("current independent adversarial review is incomplete")
    elif name == "full-test-suite":
        junit = ET.parse(artifact(receipt["junit"], synthetic=release.synthetic)).getroot()
        suites = [junit] if junit.tag == "testsuite" else list(junit.iter("testsuite"))
        if (
            receipt.get("scope") != "full_non_parity"
            or not suites
            or sum(int(s.get("tests", 0)) - int(s.get("skipped", 0)) for s in suites) <= 0
            or any(int(s.get("failures", 0)) + int(s.get("errors", 0)) for s in suites)
        ):
            raise ValueError("current full non-parity suite is not passing")


def status(release, evidence_root):
    release.verify()
    root = private_root(evidence_root, synthetic=release.synthetic)
    states = {}
    for name in GATES:
        path = root / (name + ".json")
        if not path.is_file() or path.is_symlink():
            states[name] = "missing"
            continue
        try:
            if path.resolve() != path or path.stat().st_nlink != 1:
                raise ValueError("evidence aliases are forbidden")
            receipt = json.loads(path.read_text())
            if receipt.get("schema") != f"top40-v11-{name}-v1":
                raise ValueError("a V11 execution receipt is required")
            if any(receipt.get(key) != value for key, value in binding(release).items()):
                states[name] = "stale"
            elif (
                release.synthetic
                or receipt.get("classification") != "actual_executed"
                or receipt.get("passed") is not True
            ):
                states[name] = "unqualified"
            else:
                executions(receipt, release)
                gate(name, receipt, release)
                states[name] = "verified"
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            ET.ParseError,
            QualificationError,
            GenerationError,
        ):
            states[name] = "invalid"
    return dict(
        edition="top40-v11",
        **binding(release),
        activation_authorized=False,
        qualification_evidence_complete=(
            not release.synthetic and all(value == "verified" for value in states.values())
        ),
        native_execution_implemented=True,
        ready=not release.synthetic and all(value == "verified" for value in states.values()),
        evidence=states,
        next_action="use recorded launch authorization"
        if all(value == "verified" for value in states.values()) and not release.synthetic
        else "complete the missing current qualification evidence",
    )


def require_ready(release, evidence_root):
    from crypto_trade.tournament.v9.budgets import BudgetExceeded

    result = status(release, evidence_root)
    if not result["ready"]:
        failed = {key: value for key, value in result["evidence"].items() if value != "verified"}
        raise BudgetExceeded("V11 release is not qualified: " + json.dumps(failed, sort_keys=True))
    return result
