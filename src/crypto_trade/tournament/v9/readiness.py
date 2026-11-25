"""Current executed evidence is required; copied infrastructure is never certification."""

from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path

from .policy import policy_sha256
from .verification import implementation_identity

REQUIRED = (
    "data-provenance",
    "runtime-pin",
    "isolation",
    "rehearsal",
    "performance",
    "independent-review",
    "full-test-suite",
)


def status(root):
    root = Path(root)
    identity = implementation_identity()
    evidence = {}
    for name in REQUIRED:
        path = root / (name + ".json")
        if not path.is_file() or path.is_symlink():
            evidence[name] = "missing"
            continue
        try:
            receipt = json.loads(path.read_text())
            if receipt.get("schema") != "top40-v9-" + name + "-v1":
                raise ValueError("wrong evidence schema")
            if (
                receipt.get("implementation") != identity
                or receipt.get("policy") != policy_sha256()
            ):
                evidence[name] = "stale"
            elif (
                receipt.get("classification") != "actual_executed"
                or receipt.get("passed") is not True
            ):
                evidence[name] = "unqualified"
            elif not receipt.get("executions"):
                evidence[name] = "missing_execution_receipts"
            else:
                _verify_executions(receipt, identity)
                _verify_gate(name, receipt)
                evidence[name] = "verified"
        except (ValueError, TypeError, OSError, KeyError):
            evidence[name] = "invalid"
    # The full live gates must verify their execution records. Arbitrary receipt dictionaries
    # cannot authorize activation; the existing activation journal remains a separate boundary.
    return dict(
        edition="top40-v9",
        activation_authorized=False,
        ready=all(value == "verified" for value in evidence.values()),
        implementation=identity,
        policy=policy_sha256(),
        evidence=evidence,
        next_action="complete current execution, isolation and provenance gates",
    )


def _file(entry):
    path = Path(entry["path"])
    if (
        not path.is_absolute()
        or path.is_symlink()
        or hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]
    ):
        raise ValueError("execution artifact digest mismatch")
    return path


def _verify_executions(receipt, identity):
    for execution in receipt["executions"]:
        record = json.loads(_file(execution).read_text())
        if record.get("implementation") != identity or record.get("policy") != policy_sha256():
            raise ValueError("execution was not bound to current source and policy")
        if (
            record.get("exit_code") != 0
            or not record.get("argv")
            or not record.get("started_at")
            or not record.get("completed_at")
        ):
            raise ValueError("missing actual completed execution evidence")
        _file(record["stdout"])
        _file(record["stderr"])


def _verify_gate(name, receipt):
    if name == "data-provenance":
        from .build_chain import verify

        verify(_file(receipt["chain"]), generation=Path(receipt["generation"]))
    elif name == "runtime-pin":
        from . import jail

        pin = _file(receipt["toolchain"])
        record = json.loads(pin.read_text())
        jail.verify_pinned_cli(
            Path(record["cli"]["path"]), version=record["cli"]["version"], toolchain=pin
        )
        jail.verify_runtime_release(
            Path(record["cli"]["path"]), version=record["cli"]["version"], toolchain=pin
        )
        provider = json.loads(_file(receipt["actual_provider_attestation"]).read_text())
        if (
            receipt.get("model") != "gpt-6.1-sol"
            or receipt.get("reasoning_effort") != "max"
            or provider.get("model") != "gpt-6.1-sol"
            or provider.get("effort") != "max"
            or not provider.get("response_id")
            or not isinstance(provider.get("usage"), dict)
            or provider["usage"].get("input_tokens", 0) <= 0
            or provider["usage"].get("output_tokens", 0) <= 0
        ):
            raise ValueError("actual model, effort and provider evidence required")
    elif name == "isolation":
        required = {
            "repository",
            "git_history",
            "credentials",
            "other_team",
            "sealed_data",
            "native_tools",
            "code_mode",
            "resume",
            "compaction",
            "network",
            "worker_feedback",
        }
        checks = receipt.get("checks", {})
        if (
            not required <= checks.keys()
            or not all(checks[k] is True for k in required)
            or receipt.get("synthetic_only") is not False
        ):
            raise ValueError("complete real isolation proof required")
    elif name == "full-test-suite":
        junit = ET.parse(_file(receipt["junit"])).getroot()
        suites = [junit] if junit.tag == "testsuite" else list(junit.iter("testsuite"))
        if (
            not suites
            or sum(int(s.get("tests", 0)) for s in suites) == 0
            or any(int(s.get("failures", 0)) + int(s.get("errors", 0)) for s in suites)
        ):
            raise ValueError("current suite is not passing")
    elif name == "independent-review":
        if (
            receipt.get("unresolved_findings") != []
            or receipt.get("reviewer_model") != "gpt-6.1-sol"
            or receipt.get("reasoning_effort") != "max"
        ):
            raise ValueError("independent adversarial findings remain unresolved")
    elif name == "performance":
        values = receipt["seconds"]
        if not receipt.get("two_concurrent_slots") or not receipt.get("cold_and_warm_caches"):
            raise ValueError("complete resource-envelope measurements required")
        if (
            values["validation_p95"] > 5
            or values["cached_result_p95"] > 2
            or values["standard_dual_cost_development_p95"] > 60
        ):
            raise ValueError("iteration acceptance targets failed")
    elif name == "rehearsal":
        if (
            receipt.get("complete_lifecycle") is not True
            or receipt.get("real_model_transport") is not True
            or receipt.get("actual_process_exit_codes") is not True
        ):
            raise ValueError("a complete genuine rehearsal is required")
