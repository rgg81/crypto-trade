"""Canonical recovery of an original V14 operation, without new clocks or configurations."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import socket
import stat
from datetime import UTC, datetime
from pathlib import Path

from crypto_trade.tournament.v9.artifacts import atomic_json, canonical, digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.clock import BudgetClock
from crypto_trade.tournament.v9.coordinator import _synchronize_clock_credit

from .evidence import _comparison, _executed, _read, _registry, _review, _tests, _utc, _write_once
from .paths import private_root
from .qualification import verify_report
from .release import _authority, load_release


def file_entry(path):
    path = Path(path)
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def require_closed(stage, *, synthetic=False):
    stage = private_root(stage, synthetic=synthetic)
    needle = os.fsencode(str(stage))
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        if path.parent.name == str(os.getpid()):
            continue
        try:
            if needle in path.read_bytes():
                raise BudgetExceeded("an original owned V14 process is still alive")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue


def _closed_stage(service, team, number):
    mapping_path = service.root / "native-stages" / (str(number) + ".json")
    if service.synthetic and not mapping_path.exists():
        require_closed(service.root / "numerical" / team, synthetic=True)
        return dict(scope="synthetic_operation_without_native_actor", stage=None)
    from .native import _specification
    from .workspace import verify_stage

    mapping, _ = _read(mapping_path.parent, mapping_path.name)
    release = load_release(service.release)
    if (
        mapping.get("schema") != "top40-v16-native-stage-map-v1"
        or mapping.get("release") != release.identity
        or mapping.get("round") != number
    ):
        raise ValueError("recovery must use the original release-bound native stage map")
    spec = _specification(mapping["stages"][team])
    verify_stage(spec, design=service.design, number=number, synthetic=service.synthetic)
    require_closed(spec.stage, synthetic=service.synthetic)
    require_closed(service.root / "numerical" / team, synthetic=service.synthetic)
    return dict(
        scope="actual_original_native_and_numerical_processes_closed",
        stage=str(spec.stage),
        marker=file_entry(spec.stage / "stage.json"),
    )


def _authorized(service, team, number, operation, identity, authorization, kind=None):
    service._current()
    if team not in service.ledger.teams or type(number) is not int:
        raise ValueError("declare the original V14 team and round")
    if not service.synthetic:
        release = load_release(service.release)
        request = _authority(authorization, release, "recover_v14_original_operation")
        expected = dict(team=team, round=number, operation=operation, identity=identity)
        if operation == "integrity":
            expected["cost_multiplier"] = float(kind)
        elif operation == "sealed":
            expected["phase"] = kind
        if service.context != release.binding or any(
            request.get(k) != v for k, v in expected.items()
        ):
            raise PermissionError("recovery authority must bind this original operation and source")
    closure = _closed_stage(service, team, number)
    if authorization is not None:
        closure["authority"] = file_entry(authorization)
    return closure


def operation_started(service, path, *, binding, operation, source, output, deadline=None):
    """Admit only a fixed integrity or sealed operation, with its actual host birth identity."""
    from .review import _process_identity

    if operation.get("kind") not in ("integrity", "sealed"):
        raise ValueError("an exact fixed V14 operation is required")
    source, output = (
        private_root(value, synthetic=service.synthetic) for value in (source, output)
    )
    with service.ledger.transaction() as db:
        original_round = dict(service.ledger._row(db, operation["team"], operation["round"]))
    identity = _process_identity(os.getpid())
    if identity is None:
        raise ValueError("the actual original host process identity is unavailable")
    value = dict(
        schema="top40-v16-fixed-operation-start-v1",
        binding=binding,
        operation=operation,
        source=file_entry(source),
        output=str(output),
        process=dict(pid=os.getpid(), identity=identity),
        original_round=original_round,
        budget_binding=json.loads(service.ledger._clock_binding),
        deadline_monotonic=deadline,
        started_at=datetime.now(UTC).isoformat(),
    )
    _write_once(path.parent, path.name, value)
    return value


def operation_failed(path, *, admission, error):
    root = error
    while root.__cause__ is not None:
        root = root.__cause__
    _write_once(
        path.parent,
        path.name,
        dict(
            schema="top40-v16-fixed-operation-failure-v1",
            admission=file_entry(admission),
            error_type=type(error).__name__,
            root_error_type=type(root).__name__,
            operating_fault=isinstance(root, OSError) or type(root).__name__ == "PublicationError",
            deadline_expired=getattr(error, "deadline_expired", False),
            completed_at=datetime.now(UTC).isoformat(),
        ),
    )


def operation_replay(service, grant, admission, *, binding, operation, output):
    value, _ = _read(grant.parent, grant.name)
    started, _ = _read(admission.parent, admission.name)
    original_output = (
        integrity_paths(
            service, operation["team"], operation["identity"], operation["cost_multiplier"]
        )["output"]
        if operation["kind"] == "integrity"
        else outer_paths(service, operation["team"], operation["identity"], operation["phase"])[
            "output"
        ]
    )
    if (
        value.get("schema") != "top40-v16-fixed-operation-recovery-v1"
        or value.get("binding") != binding
        or value.get("operation") != operation
        or value.get("original_admission") != file_entry(admission)
        or value.get("budget_binding") != json.loads(service.ledger._clock_binding)
        or value.get("replay_output") != str(output)
        or value.get("maximum_replays") != 1
        or value.get("extra_active_seconds") != 0
        or value.get("new_configurations") != 0
        or started.get("operation") != operation
        or started.get("binding") != binding
        or started.get("output") != str(original_output)
        or value.get("source_replacement_allowed") is not False
    ):
        raise ValueError("the fixed original operation recovery cannot change its execution")
    service.ledger.owned_artifact(started["source"], synthetic=service.synthetic)
    if value["failure"] is not None:
        service.ledger.owned_artifact(value["failure"], synthetic=service.synthetic)
    with service.ledger.transaction() as db:
        current = service.ledger._row(db, operation["team"], operation["round"])
        if current["seconds"] < value["original_round"]["seconds"]:
            raise ValueError("operation recovery cannot reset the original active clock")
    if not service.synthetic:
        authority = service.ledger.owned_artifact(value["closure"]["authority"], synthetic=False)
        request = _authority(
            authority, load_release(service.release), "recover_v14_original_operation"
        )
        expected = dict(
            team=operation["team"],
            round=operation["round"],
            operation=operation["kind"],
            identity=operation["identity"],
        )
        expected.update(
            {"cost_multiplier": operation["cost_multiplier"]}
            if operation["kind"] == "integrity"
            else {key: operation[key] for key in ("phase", "field", "opening")}
        )
        if any(request.get(key) != item for key, item in expected.items()):
            raise PermissionError("recovery authority belongs to a different original operation")
    return value


def _grant_operation(service, admission, failure, grant, *, binding, operation, output, closure):
    from .review import _process_identity

    started, _ = _read(admission.parent, admission.name)
    original_output = (
        integrity_paths(
            service, operation["team"], operation["identity"], operation["cost_multiplier"]
        )["output"]
        if operation["kind"] == "integrity"
        else outer_paths(service, operation["team"], operation["identity"], operation["phase"])[
            "output"
        ]
    )
    if (
        started.get("schema") != "top40-v16-fixed-operation-start-v1"
        or started.get("operation") != operation
        or started.get("binding") != binding
        or started.get("budget_binding") != json.loads(service.ledger._clock_binding)
        or started.get("source", {}).get("sha256") != binding["source"]
        or started.get("output") != str(original_output)
    ):
        raise ValueError("recovery lacks the exact original fixed-operation admission")
    source = service.ledger.owned_artifact(started["source"], synthetic=service.synthetic)
    require_closed(source, synthetic=service.synthetic)
    require_closed(started["output"], synthetic=service.synthetic)
    process = started["process"]
    if (
        type(process.get("pid")) is not int
        or process["pid"] <= 0
        or type(process.get("identity")) is not dict
        or set(process["identity"]) != {"boot_id", "start_ticks"}
        or not isinstance(process["identity"]["boot_id"], str)
        or not process["identity"]["boot_id"]
        or not isinstance(process["identity"]["start_ticks"], str)
        or not process["identity"]["start_ticks"].isdigit()
    ):
        raise ValueError("the original host PID and birth identity are required")
    current = _process_identity(process["pid"])
    dead = current is None or current != process["identity"]
    witness = None
    if failure.exists():
        failed, _ = _read(failure.parent, failure.name)
        if (
            failed.get("schema") != "top40-v16-fixed-operation-failure-v1"
            or failed.get("admission") != file_entry(admission)
            or failed.get("operating_fault") is not True
            or failed.get("deadline_expired") is True
        ):
            raise BudgetExceeded("completed checks, strategy failures and deadlines cannot replay")
        witness = file_entry(failure)
    elif not dead:
        raise BudgetExceeded(
            "the original host is alive without a completed operating-fault witness"
        )
    with service.ledger.transaction() as db:
        original_round = dict(service.ledger._row(db, operation["team"], operation["round"]))
    value = dict(
        schema="top40-v16-fixed-operation-recovery-v1",
        binding=binding,
        operation=operation,
        budget_binding=json.loads(service.ledger._clock_binding),
        original_admission=file_entry(admission),
        failure=witness,
        original_round=original_round,
        closure=closure
        | dict(
            original_host=process,
            observed_host_dead=dead,
            observed_host_identity=current,
            workers_observed_closed_at=datetime.now(UTC).isoformat(),
        ),
        replay_output=str(output),
        maximum_replays=1,
        extra_active_seconds=0,
        new_configurations=0,
        source_replacement_allowed=False,
        recorded_at=datetime.now(UTC).isoformat(),
    )
    if grant.exists():
        raise BudgetExceeded(
            "the one original operating-fault replay is already reserved or consumed"
        )
    _write_once(grant.parent, grant.name, value)
    return dict(
        replay_authorized=True,
        maximum_replays=1,
        new_configurations=0,
        extra_active_seconds=0,
        original_partials_preserved=True,
        feedback_authorized=False,
    )


def integrity_paths(service, team, identity, cost, *, replay=False):
    root = private_root(service.root / "integrity" / team / identity, synthetic=service.synthetic)
    prefix = "cost-" + str(float(cost))
    attempt = root / (prefix + "-replay-1") if replay else root
    return dict(
        root=root,
        admission=attempt / ("started.json" if replay else prefix + "-started.json"),
        failure=attempt / ("failed.json" if replay else prefix + "-failed.json"),
        result=attempt / ("result.json" if replay else prefix + "-result.json"),
        output=attempt / ("execution" if replay else prefix + "-execution"),
        receipt=root / (prefix + ".json"),
        grant=root / (prefix + "-recovery.json"),
    )


def publish_integrity(service, paths, *, binding, cost):
    raw, _ = _read(paths["result"].parent, paths["result"].name)
    started, _ = _read(paths["admission"].parent, paths["admission"].name)
    proof = raw.get("proof", {})
    if (
        raw.get("schema") != "top40-v16-candidate-integrity-v1"
        or raw.get("binding") != binding
        or raw.get("cost_multiplier") != cost
        or started.get("binding") != binding
        or proof.get("source") != binding["source"]
        or proof.get("data") != binding["data"]
        or proof.get("runtime") != binding["implementation"]
        or proof.get("schema") != "top40-v16-coupled-integrity-v1"
        or raw.get("classification") != binding["classification"]
        or digest(proof.get("configuration")) != binding["configuration"]
        or proof.get("cost_multiplier") != cost
        or type(proof.get("passed")) is not bool
        or type(raw.get("completed_within_deadline")) is not bool
        or raw.get("deadline_monotonic") != started.get("deadline_monotonic")
        or raw["completed_within_deadline"]
        != (raw["completed_monotonic"] < raw["deadline_monotonic"])
    ):
        raise ValueError("completed integrity proof differs from its original execution")
    receipt = raw | dict(
        admission=file_entry(paths["admission"]), result=file_entry(paths["result"])
    )
    target = paths["receipt"]
    if target.exists():
        if _read(target.parent, target.name)[0] != receipt:
            raise ValueError("a completed integrity verdict cannot be replaced")
    else:
        _write_once(target.parent, target.name, receipt)
    return receipt


def verify_integrity_receipt(service, path, *, binding, cost):
    receipt, _ = _read(path.parent, path.name)
    paths = dict(receipt=path)
    for key in ("admission", "result"):
        paths[key] = service.ledger.owned_artifact(receipt[key], synthetic=service.synthetic)
    return publish_integrity(service, paths, binding=binding, cost=cost)


def outer_paths(service, team, identity, phase, *, replay=False):
    original = private_root(
        service.root / "sealed" / phase / team / identity, synthetic=service.synthetic
    )
    prefix = identity + ("-replay-1" if replay else "")
    return dict(
        root=original.parent,
        admission=original.parent / (prefix + "-started.json"),
        failure=original.parent / (prefix + "-failed.json"),
        output=original / "replay-1" if replay else original,
        grant=original.parent / (identity + "-recovery.json"),
    )


def validate_fault_witness(ledger, evidence, *, require_current_closure=False):
    path = ledger.owned_artifact(evidence, synthetic=ledger.synthetic)
    proof, _ = _read(path.parent, path.name)
    expected = {
        "schema",
        "budget_binding",
        "team",
        "round",
        "identity",
        "original_ticket",
        "failure",
        "closure",
        "recorded_at",
    }
    if (
        type(proof) is not dict
        or set(proof) != expected
        or proof["schema"] != "top40-v16-original-ticket-fault-v1"
        or proof["budget_binding"] != json.loads(ledger._clock_binding)
    ):
        raise ValueError("an exact current V14 original-ticket operating-fault witness is required")
    failure_path = ledger.owned_artifact(proof["failure"], synthetic=ledger.synthetic)
    failure, _ = _read(failure_path.parent, failure_path.name)
    context = json.loads(ledger._clock_binding)["binding"]["execution"]
    if (
        failure.get("schema") != "top40-v16-numerical-failure-v1"
        or failure.get("error_type") not in ("OSError", "TimeoutError", "PublicationError")
        or failure.get("performance_complete") is not False
        or any(failure.get("binding", {}).get(k) != v for k, v in context.items())
    ):
        raise ValueError(
            "economic rejection, exhausted research and changed source are not operating faults"
        )
    if proof["closure"]["stage"] is not None:
        marker = ledger.owned_artifact(proof["closure"]["marker"], synthetic=ledger.synthetic)
        raw, _ = _read(marker.parent, marker.name)
        if (
            raw.get("schema") != "top40-v16-stage-v1"
            or raw.get("team") != proof["team"]
            or raw.get("round") != proof["round"]
            or raw.get("design") != context["design"]
        ):
            raise ValueError("the closed actor belongs to another original research scope")
        if require_current_closure:
            require_closed(proof["closure"]["stage"], synthetic=ledger.synthetic)
    elif not ledger.synthetic:
        raise ValueError("actual recovery requires its original native actor closure")
    return proof


def quarantine_inference(ledger, request_id, *, evidence):
    """Close an operational hold; its original unknown charge remains fully retained."""
    try:
        path = ledger.owned_artifact(evidence, synthetic=ledger.synthetic)
    except (KeyError, ValueError, TypeError) as error:
        raise PermissionError("unknown V14 charges require canonical recovery evidence") from error
    proof, _ = _read(path.parent, path.name)
    if proof.get("schema") not in (
        "top40-v16-closed-inference-v1",
        "top40-v16-closed-review-inference-v1",
    ) or proof.get("budget_binding") != json.loads(ledger._clock_binding):
        raise ValueError("older quarantine grants cannot authorize V14 recovery")
    original = proof["request"]
    if (
        original.get("id") != request_id
        or original.get("team") not in ledger.teams
        or original.get("used") is not None
        or original.get("status") not in ("pending", "unknown")
    ):
        raise ValueError("the exact original unsettled request must remain present")
    stage = proof["stage"]
    require_closed(stage, synthetic=ledger.synthetic)
    marker_path = ledger.owned_artifact(proof["stage_marker"], synthetic=ledger.synthetic)
    marker, _ = _read(marker_path.parent, marker_path.name)
    context = json.loads(ledger._clock_binding)["binding"]["execution"]
    if (
        marker.get("schema") != "top40-v16-stage-v1"
        or marker.get("team") != original["team"]
        or marker.get("round") != original["round"]
        or marker.get("design") != context["design"]
        or marker_path.parent != Path(stage)
    ):
        raise ValueError("unknown usage closure crosses the original native actor")
    receipt_path = ledger.owned_artifact(proof["native_receipt"], synthetic=ledger.synthetic)
    receipt, _ = _read(receipt_path.parent, receipt_path.name)
    if type(receipt.get("exit_code")) is not int or receipt.get("init_ok") is not True:
        raise ValueError("the original initialized native process must have a terminal receipt")
    log = ledger.owned_artifact(proof["provider_records"], synthetic=ledger.synthetic)
    if proof["schema"] == "top40-v16-closed-review-inference-v1":
        from .review import closed_request_usage

        root = private_root(proof["review_root"], synthetic=ledger.synthetic)
        request, _ = _read(root, "request.json")
        if any(request.get("binding", {}).get(key) != value for key, value in context.items()):
            raise ValueError("review closure differs from its original research execution")
        retained = closed_request_usage(
            root,
            request_id=request_id,
            binding=request["binding"],
            team=original["team"],
            number=original["round"],
        )
        if retained["usage"] is not None:
            raise BudgetExceeded("known original review usage must be settled, never quarantined")
        if proof["provider_records"] not in retained["artifacts"]:
            raise ValueError("the original review event stream must remain retained")
        state_path = ledger.owned_artifact(proof["previous_state"], synthetic=ledger.synthetic)
        state, _ = _read(state_path.parent, state_path.name)
        if state.get("team") != original["team"]:
            raise ValueError("the original review belongs to another native actor")
        return _retain_quarantine(ledger, request_id, original, proof)
    records = [json.loads(line) for line in log.read_text().splitlines()]
    own = [row for row in records if row.get("id") == request_id]
    if not any(row.get("event") == "request" for row in own) or any(
        row.get("usage") or row.get("usage_known") or row.get("event") == "completed" for row in own
    ):
        raise BudgetExceeded(
            "known original usage must be settled rather than hidden in quarantine"
        )
    state_path = ledger.owned_artifact(proof["previous_state"], synthetic=ledger.synthetic)
    state, _ = _read(state_path.parent, state_path.name)
    requests = [row for row in own if row.get("event") == "request"]
    if (
        len(requests) != 1
        or state.get("team") != original["team"]
        or requests[0].get("scope", {}).get("thread_id") not in state.get("sessions", {}).values()
    ):
        raise ValueError("the unknown request must belong to the original attested conversation")
    return _retain_quarantine(ledger, request_id, original, proof)


def _retain_quarantine(ledger, request_id, original, proof):
    with ledger.transaction() as db:
        current = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        row = ledger._row(db, original["team"], original["round"])
        if (
            current is None
            or dict(current) not in (original, original | {"status": "unknown"})
            or row["running"] is not None
            or row["closed"]
        ):
            raise BudgetExceeded(
                "only a stopped original unfinished actor can close an unknown hold"
            )
    ledger.mark_unknown(request_id)
    body = canonical(proof).decode()
    with ledger.transaction() as db:
        previous = db.execute(
            "SELECT proof FROM usage_quarantines WHERE request_id=?", (request_id,)
        ).fetchone()
        if previous is not None and previous[0] != body:
            raise ValueError("original quarantine evidence cannot change")
        db.execute(
            "INSERT OR IGNORE INTO usage_quarantines VALUES(?,?,?)",
            (request_id, body, hashlib.sha256(body.encode()).hexdigest()),
        )


def _closed_round(service, team, number):
    with service.ledger.transaction() as db:
        row = dict(service.ledger._row(db, team, number))
        if row["running"] is not None or row["closed"]:
            raise BudgetExceeded("park the original actor before recovering its fixed operation")
        return row


def _recover_review(service, team, number, identity, kind, closure):
    if kind not in ("economic", "controls"):
        raise ValueError("declare the original substantive review kind")
    registry = service.root / "evidence" / team / identity
    registration, _ = _read(registry, "registration.json")
    context = registration["binding"]
    _registry(registry, context)
    provider = registry / "provider-reviews" / kind
    request, _ = _read(provider, "request.json")
    response, _ = _read(provider, "response.json")
    if (provider / "process-closed.json").exists():
        process, _ = _read(provider, "process-closed.json")
        if process.get("deadline_exceeded") is True:
            raise BudgetExceeded("a late review cannot acquire eligibility through format recovery")
    if (provider / "failed.json").exists():
        failed, _ = _read(provider, "failed.json")
        if failed.get("deadline_exceeded") is True:
            raise BudgetExceeded(
                "an expired original review cannot be republished as on-time evidence"
            )
    if (
        request["binding"] != context
        or (request.get("team"), request.get("round")) != (team, number)
        or response["request"] != digest(request)
        or response["receipt"].get("model") != "gpt-6.1-sol"
        or response["receipt"].get("effort") != "max"
        or response.get("completed_monotonic", 0) > request.get("deadline_monotonic", 0)
    ):
        raise ValueError("format recovery cannot replace or reinterpret another original review")
    with service.ledger.transaction() as db:
        billed = db.execute("SELECT * FROM requests WHERE id=?", (request["id"],)).fetchone()
        if (
            billed is None
            or billed["status"] != "settled"
            or (billed["team"], billed["round"]) != (team, number)
        ):
            raise BudgetExceeded("original review usage must reconcile before format publication")
        charged = billed["used"]
    if not service.synthetic:
        from .review import closed_request_usage

        original = closed_request_usage(
            provider, request_id=request["id"], binding=context, team=team, number=number
        )
        if (
            original["usage"] is None
            or charged != original["usage"]["input_tokens"] + original["usage"]["output_tokens"]
        ):
            raise BudgetExceeded("format repair requires the exact closed original provider usage")
    text = response["text"].strip()
    method = "exact_original_json_publication"
    if text.startswith(("```json\n", "```\n")) and text.endswith("\n```"):
        text = text.split("\n", 1)[1].rsplit("\n", 1)[0]
        method = "remove_one_markdown_fence_without_changing_original_json"
    from .review import _strict_json

    value = _strict_json(text)
    _review(value, kind, registration["registration"], context)
    target = f"reviews/{kind}-receipt.json"
    if (registry / target).exists():
        raise BudgetExceeded("a completed economic rejection cannot be retried for approval")
    recovery = dict(
        schema="top40-v16-original-review-format-recovery-v1",
        binding=context,
        registration=registration["identity"],
        kind=kind,
        closure=closure,
        request=file_entry(provider / "request.json"),
        response=file_entry(provider / "response.json"),
        parser=method,
        semantic_content_unchanged=True,
        paid_requests_added=0,
        original_status=value["status"],
        recovered_at=datetime.now(UTC).isoformat(),
    )
    _write_once(registry, f"recoveries/{kind}-format.json", recovery)
    ticket, ticket_sha = _read(registry, f"reviews/{kind}-started.json")
    if ticket["binding"] != context or ticket["registration"] != registration["identity"]:
        raise ValueError("the original host review admission differs")
    artifact_name = f"reviews/{kind}.json"
    if (registry / artifact_name).exists():
        if _read(registry, artifact_name)[0] != value:
            raise ValueError("recovery cannot rewrite an already published review")
    else:
        _write_once(registry, artifact_name, value)
    receipt = dict(
        schema="top40-v16-evidence-execution-v1",
        binding=context,
        registration=registration["identity"],
        kind="review",
        id=kind,
        started_at=ticket["started_at"],
        completed_at=datetime.now(UTC).isoformat(),
        artifact=dict(path=artifact_name, sha256=digest(value)),
        start_sha256=ticket_sha,
        producer="isolated_organizer",
    )
    _write_once(registry, target, receipt)
    return recovery


def recover(service, *, team, number, operation, identity=None, kind=None, authorization=None):
    """Authorize one exact replay, finish publication, or preserve an original review verbatim."""
    if operation not in ("host", "ticket", "publication", "review-format", "integrity", "sealed"):
        raise ValueError("unknown canonical V14 recovery operation")
    closure = _authorized(service, team, number, operation, identity, authorization, kind)
    if operation == "host":
        return recover_host(service, team=team, number=number, closure=closure)
    if operation == "sealed":
        return _recover_sealed(service, team, number, identity, kind, closure)
    original_round = _closed_round(service, team, number)
    if operation == "integrity":
        return _recover_integrity(service, team, number, identity, kind, closure)
    if operation == "review-format":
        return _recover_review(service, team, number, identity, kind, closure)
    if operation == "publication" and kind is not None:
        return _recover_comparison(service, team, number, identity, kind, closure, original_round)
    with service.ledger.transaction() as db:
        row = db.execute(
            "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
            (team, number, identity),
        ).fetchone()
        if row is None or (
            row["status"] not in ("begun", "failed")
            and not (operation == "publication" and row["status"] in ("complete", "cached"))
        ):
            raise BudgetExceeded("completed or rejected performance cannot be replayed")
        original = dict(row)
    if original["status"] in ("complete", "cached"):
        path = service.numerical_report_path(team, identity)
        report = verify_report(path, binding=json.loads(path.read_text())["binding"])
        if digest(report) != original["result_sha256"]:
            raise ValueError("duplicate publication differs from its original completed ticket")
        assessment = _recover_assessment(service, team, number, identity)
        return dict(
            publication_completed=True,
            numerical_reexecuted=False,
            original_identity=identity,
            duplicate_acknowledgment=True,
            assessment_publication_completed=assessment,
            feedback_authorized=False,
        )
    directory = service.root / "numerical" / team / identity
    if operation == "publication":
        report_path = directory / "report.json"
        started, _ = _read(directory, "started.json")
        if any(started["binding"].get(k) != v for k, v in service.context.items()):
            raise ValueError("publication changed the original execution source or context")
        if original["status"] != "begun":
            raise BudgetExceeded("failed research cannot be promoted by a publication-only repair")
        report = verify_report(report_path, binding=started["binding"])
        service.publish_numerical(team, identity, report_path, report)
        service.ledger.finish_configuration(
            team, number, identity, status="complete", result_sha256=digest(report)
        )
        return dict(
            publication_completed=True, numerical_reexecuted=False, original_identity=identity
        )
    if (directory / "report.json").exists():
        raise BudgetExceeded(
            "completed original output requires publication reconciliation, not a fresh run"
        )
    failure_path = directory / "failed.json"
    failure, _ = _read(directory, failure_path.name)
    if failure.get("error_type") not in ("OSError", "TimeoutError", "PublicationError"):
        raise BudgetExceeded(
            "strategy failures and exhausted clocks cannot receive an operating-fault replay"
        )
    proof = dict(
        schema="top40-v16-original-ticket-fault-v1",
        budget_binding=json.loads(service.ledger._clock_binding),
        team=team,
        round=number,
        identity=identity,
        original_ticket=original,
        failure=file_entry(failure_path),
        closure=closure,
        recorded_at=datetime.now(UTC).isoformat(),
    )
    relative = f"recoveries/{team}/{number}/{identity}-ticket.json"
    _write_once(service.root, relative, proof)
    service.ledger.authorize_ticket_replay(
        team, number, identity, evidence=file_entry(service.root / relative)
    )
    return dict(
        replay_authorized=True,
        maximum_replays=1,
        original_identity=identity,
        new_configurations=0,
        extra_active_seconds=0,
        unknown_charges_preserved=True,
    )


def _recover_assessment(service, team, number, identity):
    relative = f"assessments/{team}/{number}/{identity}.json"
    if not (service.root / relative).exists():
        return False
    report, sha = _read(service.root, relative)
    if (report.get("team"), report.get("round"), report.get("identity")) != (
        team,
        number,
        identity,
    ) or any(report.get("binding", {}).get(key) != value for key, value in service.context.items()):
        raise ValueError("assessment publication changed the original candidate or execution")
    with service.ledger.transaction() as db:
        plan = db.execute(
            "SELECT * FROM diagnostic_plans WHERE team=? AND round=? AND identity=?",
            (team, number, report["diagnostic_plan"]),
        ).fetchone()
        if (
            plan is None
            or {"identity": identity, "kind": "main"}
            not in json.loads(plan["specification"])["configurations"]
        ):
            raise ValueError("assessment publication requires the exact original diagnostic plan")
    service._verify_assessment(report)
    service.ledger.retain_assessment(team, number, identity, sha)
    service.ledger.complete_plan(team, number, report["diagnostic_plan"])
    return True


def _recover_integrity(service, team, number, identity, selector, closure):
    cost = float(selector)
    if cost not in service.design["execution"]["cost_multipliers"]:
        raise ValueError("declare the original integrity cost view")
    paths = integrity_paths(service, team, identity, cost)
    original, _ = _read(paths["admission"].parent, paths["admission"].name)
    binding = original["binding"]
    operation = dict(
        kind="integrity", team=team, round=number, identity=identity, cost_multiplier=cost
    )
    if (
        original.get("operation") != operation
        or any(binding.get(key) != value for key, value in service.context.items())
        or digest(dict(schema="top40-v16-replay-v1", team=team, **binding)) != identity
    ):
        raise ValueError("integrity recovery belongs to a different original candidate")
    require_closed(original["source"]["path"], synthetic=service.synthetic)
    if paths["receipt"].exists():
        receipt = verify_integrity_receipt(service, paths["receipt"], binding=binding, cost=cost)
        return dict(
            publication_completed=True,
            numerical_reexecuted=False,
            verdict_passed=receipt["proof"]["passed"],
            completed_within_deadline=receipt["completed_within_deadline"],
            feedback_authorized=False,
        )
    selected = paths
    if paths["grant"].exists():
        selected = integrity_paths(service, team, identity, cost, replay=True)
        operation_replay(
            service,
            paths["grant"],
            paths["admission"],
            binding=binding,
            operation=operation,
            output=selected["output"],
        )
    if selected["result"].exists():
        receipt = publish_integrity(service, selected, binding=binding, cost=cost)
        return dict(
            publication_completed=True,
            numerical_reexecuted=False,
            verdict_passed=receipt["proof"]["passed"],
            completed_within_deadline=receipt["completed_within_deadline"],
            feedback_authorized=False,
        )
    if paths["grant"].exists():
        raise BudgetExceeded(
            "the one original integrity replay remains incomplete; it cannot reroll"
        )
    replay = integrity_paths(service, team, identity, cost, replay=True)
    return _grant_operation(
        service,
        paths["admission"],
        paths["failure"],
        paths["grant"],
        binding=binding,
        operation=operation,
        output=replay["output"],
        closure=closure,
    )


def _recover_sealed(service, team, number, identity, phase, closure):
    from .sealed import _verify_outer_partials, _verify_outer_report

    if phase not in ("holdout", "catchup"):
        raise ValueError("declare the original sealed phase")
    field, _ = _read(service.root, "sealed/field.json")
    if field.get("binding") != service.context or field.get("identity") != digest(
        {key: value for key, value in field.items() if key != "identity"}
    ):
        raise ValueError("the original complete field changed")
    with service.ledger.transaction() as db:
        rounds = db.execute("SELECT closed FROM rounds").fetchall()
        if (
            not db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone()
            or len(rounds) != len(service.ledger.teams) * service.ledger.limits.rounds
            or not all(row["closed"] for row in rounds)
        ):
            raise BudgetExceeded(
                "sealed recovery requires the original complete closed research field"
            )
    entries = [
        entry
        for entry in field["entries"]
        if (entry["team"], entry["candidate"]) == (team, identity)
    ]
    if len(entries) != 1 or entries[0].get("round") != number:
        raise ValueError("sealed recovery cannot select another source, field or research round")
    entry = entries[0]
    request, _ = _read(service.root, f"sealed/{phase}-opening.json")
    operation = dict(
        kind="sealed",
        team=team,
        round=number,
        identity=identity,
        phase=phase,
        field=field["identity"],
        opening=digest(request),
    )
    if not service.synthetic:
        authority = service.ledger.owned_artifact(closure["authority"], synthetic=False)
        grant = _authority(
            authority, load_release(service.release), "recover_v14_original_operation"
        )
        if any(grant.get(key) != operation[key] for key in ("phase", "field", "opening")):
            raise PermissionError("sealed recovery must bind its exact original opening authority")
    paths = outer_paths(service, team, identity, phase)
    original, _ = _read(paths["admission"].parent, paths["admission"].name)
    if original.get("operation") != operation or original.get("binding") != entry["binding"]:
        raise ValueError("sealed recovery cannot replace its original phase admission")
    require_closed(entry["source"], synthetic=service.synthetic)
    if (paths["output"] / "report.json").exists():
        report = _verify_outer_report(
            paths["output"] / "report.json",
            binding=entry["binding"],
            phase=phase,
            design=service.design,
        )
        return dict(
            publication_completed=True,
            numerical_reexecuted=False,
            original_numerical_status=report["numerical_status"],
            feedback_authorized=False,
        )
    replay = outer_paths(service, team, identity, phase, replay=True)
    if paths["grant"].exists():
        operation_replay(
            service,
            paths["grant"],
            paths["admission"],
            binding=entry["binding"],
            operation=operation,
            output=replay["output"],
        )
        report_path = replay["output"] / "report.json"
        if report_path.exists():
            _verify_outer_partials(paths["output"], replay["output"])
            report = _verify_outer_report(
                report_path, binding=entry["binding"], phase=phase, design=service.design
            )
            return dict(
                publication_completed=True,
                numerical_reexecuted=False,
                original_numerical_status=report["numerical_status"],
                feedback_authorized=False,
            )
        raise BudgetExceeded("the one original sealed replay remains incomplete; it cannot reroll")
    return _grant_operation(
        service,
        paths["admission"],
        paths["failure"],
        paths["grant"],
        binding=entry["binding"],
        operation=operation,
        output=replay["output"],
        closure=closure,
    )


def _recover_comparison(service, team, number, identity, test_id, closure, original_round):
    registry = service.root / "evidence" / team / identity
    record, _ = _read(registry, "registration.json")
    context = record["binding"]
    _registry(registry, context)
    if (
        any(context.get(key) != value for key, value in service.context.items())
        or digest(dict(schema="top40-v16-replay-v1", team=team, **context)) != identity
        or test_id not in _tests(record["registration"])
    ):
        raise ValueError("comparison publication must use the exact original candidate and test")
    component, test = _tests(record["registration"])[test_id]
    original, original_sha = _read(registry, f"comparisons/{test_id}-started.json")
    if original != dict(
        schema="top40-v16-evidence-start-v1",
        binding=context,
        registration=record["identity"],
        kind="comparison",
        id=test_id,
        started_at=original.get("started_at"),
    ):
        raise ValueError("comparison publication lacks the original immutable execution admission")
    if not (_utc(record["committed_at"]) <= _utc(original["started_at"]) <= datetime.now(UTC)) or (
        not service.synthetic
        and _utc(original["started_at"]).timestamp() > original_round["last_time"]
    ):
        raise ValueError("comparison admission must precede the observed original clock closure")
    previous = _executed(registry, "comparison", test_id, record)
    executions = []
    for binding in (context, context | test["control"]):
        replay = digest(dict(schema="top40-v16-replay-v1", team=team, **binding))
        with service.ledger.transaction() as db:
            ticket = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, replay),
            ).fetchone()
            if ticket is None or ticket["status"] not in ("complete", "cached"):
                raise BudgetExceeded(
                    "only already completed original main/control frames can publish"
                )
            expected_sha = ticket["result_sha256"]
        path = service.numerical_report_path(team, replay)
        report = verify_report(path, binding=binding)
        if digest(report) != expected_sha:
            raise ValueError("comparison recovery cannot replace its original measured ticket")
        executions.append((path.parent, report))
    if previous is not None:
        _comparison(previous, component, test, record["identity"], context)
        return dict(
            publication_completed=True,
            duplicate_acknowledgment=True,
            numerical_reexecuted=False,
            feedback_authorized=False,
        )
    value = service._component_measurements(
        record["registration"], component, test, context, *executions
    )
    _comparison(value, component, test, record["identity"], context)
    recovery = dict(
        schema="top40-v16-original-comparison-publication-v1",
        binding=context,
        registration=record["identity"],
        test=test_id,
        original_start_sha256=original_sha,
        raw_reports=[file_entry(directory / "report.json") for directory, _ in executions],
        closure=closure,
        original_round=original_round,
        recorded_at=datetime.now(UTC).isoformat(),
        extra_active_seconds=0,
        new_configurations=0,
        numerical_reexecuted=False,
        paid_requests_added=0,
        feedback_authorized=False,
    )
    relative = f"recoveries/{test_id}-comparison-publication.json"
    if (registry / relative).exists():
        retained, _ = _read(registry, relative)
        for key in ("binding", "registration", "test", "original_start_sha256", "raw_reports"):
            if retained.get(key) != recovery[key]:
                raise ValueError("original comparison publication recovery cannot change")
    else:
        _write_once(registry, relative, recovery)
    artifact_name = f"comparisons/{test_id}.json"
    if (registry / artifact_name).exists():
        if _read(registry, artifact_name)[1] != digest(value):
            raise ValueError("publication recovery cannot rewrite original comparison observations")
    else:
        _write_once(registry, artifact_name, value)
    receipt = dict(
        schema="top40-v16-evidence-execution-v1",
        binding=context,
        registration=record["identity"],
        kind="comparison",
        id=test_id,
        started_at=original["started_at"],
        completed_at=datetime.now(UTC).isoformat(),
        artifact=dict(path=artifact_name, sha256=digest(value)),
        start_sha256=original_sha,
        producer="isolated_organizer",
    )
    _write_once(registry, f"comparisons/{test_id}-receipt.json", receipt)
    _executed(registry, "comparison", test_id, record)
    return dict(
        publication_completed=True,
        numerical_reexecuted=False,
        paid_requests_added=0,
        new_configurations=0,
        extra_active_seconds=0,
        feedback_authorized=False,
    )


def recover_host(service, *, team, number, closure):
    """Resume the same native threads and clocks only after observed closure and usage audit."""
    from .native import NativeLedger, RoundService
    from .policy import engine_policy

    native = RoundService(service, number)
    state_path = native.root / "sessions" / (team + ".json")
    state, _ = _read(state_path.parent, state_path.name)
    if (
        state.get("team") != team
        or type(state.get("attempts")) is not int
        or state["attempts"] < 0
        or type(state.get("sessions")) is not dict
        or not state["sessions"]
        or any(
            role not in ("researcher", "engineer") or type(thread) is not str or not thread
            for role, thread in state["sessions"].items()
        )
    ):
        raise ValueError("recovery must preserve the original admitted native actor and counter")
    if (native.root / "stops" / (team + ".json")).exists():
        raise BudgetExceeded(
            "an explicit participant withdrawal cannot be reopened by operating recovery"
        )
    if state.get("status") not in (
        "running",
        "organizer_recovery_required",
        "recovery_required",
        "usage_reconciliation_required",
        "inference_admission_refused",
    ):
        raise BudgetExceeded("only an original parked operating-fault actor can resume")
    archive = service.root / "recoveries" / team / str(number)
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    saved = archive / ("state-" + digest(state) + ".json")
    if not saved.exists():
        _write_once(archive, saved.name, state)
    with service.ledger.transaction() as db:
        row = dict(service.ledger._row(db, team, number))
    if row["closed"]:
        raise BudgetExceeded("completed research cannot reopen through operational recovery")
    if row["running"] is not None:
        # No unobserved outage is subtracted: charge through this first observed closed state.
        observed = service.ledger.now()
        _write_once(
            archive,
            "observed-closure-" + digest(state) + ".json",
            dict(
                binding=service.context,
                stage=closure,
                observed_closed_at=observed,
                exact_process_exit_time_known=False,
                guessed_downtime_credit_seconds=0,
            ),
        )
        service.ledger.stop(team, number, ended_at=observed)
    row = _closed_round(service, team, number)
    policy = engine_policy(service.design, team=team)
    clock = BudgetClock(
        service.root / "native-clocks" / str(number) / (team + ".json"),
        team=team,
        round_id="research",
        budget_seconds=service.ledger.limits.round_seconds,
        policy=policy,
    )
    if clock.open_segment is not None:
        if row["last_time"] is None:
            raise BudgetExceeded("the original native clock lacks an observed closing time")
        clock.end_segment(
            row["last_time"],
            stall_seconds=clock.open_segment.stall_s,
            suspend_seconds=clock.open_segment.suspend_s,
        )
    if clock.segments:
        _synchronize_clock_credit(
            NativeLedger(native),
            team,
            clock,
            clock.segments[-1].segment_id,
            policy=policy,
            seconds=service.ledger.limits.round_seconds,
        )
    with service.ledger.transaction() as db:
        held = service.ledger._quarantined(db, team)
        pending = [
            dict(value)
            for value in db.execute(
                "SELECT * FROM requests WHERE team=? AND status!='settled'", (team,)
            )
            if value["id"] not in held
        ]
    for request in pending:
        if request["round"] != number:
            raise BudgetExceeded("recover each unknown request in its original native round")
        if request["id"].startswith("v14-review-"):
            _recover_review_usage(service, native, request, closure, saved, archive)
            continue
        matches = []
        for log in native.root.rglob("*.inference.jsonl"):
            records = [json.loads(line) for line in log.read_text().splitlines()]
            own = [value for value in records if value.get("id") == request["id"]]
            if own:
                matches.append((log, own))
        if len(matches) != 1:
            raise BudgetExceeded(
                "original request records are missing or ambiguous; unknown charge remains held"
            )
        log, records = matches[0]
        usages = {
            (value["usage"]["input_tokens"], value["usage"]["output_tokens"])
            for value in records
            if value.get("usage")
        }
        if usages:
            if len(usages) != 1:
                raise BudgetExceeded("original actual usage records conflict")
            inputs, outputs = usages.pop()
            service.ledger.settle_inference(
                request["id"], input_tokens=inputs, output_tokens=outputs
            )
            continue
        receipt = (
            native.root / "session-receipts" / (log.name.removesuffix(".inference.jsonl") + ".json")
        )
        if not receipt.exists() or closure["stage"] is None:
            raise BudgetExceeded(
                "unknown charges need the original terminal native receipt and stage"
            )
        proof = dict(
            schema="top40-v16-closed-inference-v1",
            budget_binding=json.loads(service.ledger._clock_binding),
            request=request,
            stage=closure["stage"],
            stage_marker=closure["marker"],
            native_receipt=file_entry(receipt),
            provider_records=file_entry(log),
            previous_state=file_entry(saved),
        )
        target = archive / ("unknown-" + request["id"] + ".json")
        if not target.exists():
            _write_once(archive, target.name, proof)
        service.ledger.quarantine_inference(request["id"], evidence=file_entry(target))
    reclaim_socket(Path(closure["stage"]) / "model.sock") if closure["stage"] is not None else None
    grant_path = archive / "host-recovery.json"
    if grant_path.exists():
        grant, _ = _read(archive, grant_path.name)
        if (
            grant["original_state"]["sha256"] != digest(state)
            or grant["binding"] != service.context
        ):
            raise BudgetExceeded(
                "one original native-round recovery cannot grant repeated extra attempts"
            )
    else:
        clock_bytes = clock.path.read_bytes()
        clock_snapshot = archive / ("clock-" + hashlib.sha256(clock_bytes).hexdigest() + ".json")
        if not clock_snapshot.exists():
            with clock_snapshot.open("xb") as stream:
                stream.write(clock_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            clock_snapshot.chmod(0o400)
        grant = dict(
            schema="top40-v16-host-recovery-v1",
            binding=service.context,
            team=team,
            round=number,
            original_state=file_entry(saved),
            original_sessions=state["sessions"],
            prior_attempts=state["attempts"],
            closure=closure,
            clock=file_entry(clock_snapshot),
            authorized_status="between_segments",
            extra_attempts=1,
            extra_active_seconds=0,
            extra_configurations=0,
            source_replacement_allowed=False,
            issued_at=datetime.now(UTC).isoformat(),
        )
        _write_once(archive, grant_path.name, grant)
    state["status"] = "between_segments"
    state["message"] = state.get("message", "") + (
        " Organizer recovery: prior transient process handles are closed. Continue the same native "
        "thread from your own saved lane. Original active clocks, tickets and known/unknown usage "
        "remain; no new research allocation or strategy replacement was granted."
    )
    state.setdefault("recoveries", []).append(file_entry(saved))
    state.setdefault("host_recovery_grants", []).append(file_entry(grant_path))
    atomic_json(state_path, state)
    return dict(
        recovered=True,
        grant=file_entry(grant_path),
        sessions_preserved=state["sessions"],
        original_clocks_preserved=True,
        known_usage_reconciled=True,
        unknown_charges_preserved=True,
        extra_active_seconds=0,
    )


def _recover_review_usage(service, native, request, closure, saved, archive):
    from .review import closed_request_usage

    matches = []
    for path in (service.root / "evidence" / request["team"]).glob(
        "*/provider-reviews/*/request.json"
    ):
        raw, _ = _read(path.parent, path.name)
        if raw.get("id") == request["id"]:
            matches.append((path.parent, raw))
    if len(matches) != 1:
        raise BudgetExceeded("the original bounded host review request is missing or ambiguous")
    root, raw = matches[0]
    result = closed_request_usage(
        root,
        request_id=request["id"],
        binding=raw["binding"],
        team=request["team"],
        number=request["round"],
    )
    if result["usage"] is not None:
        service.ledger.settle_inference(
            request["id"],
            input_tokens=result["usage"]["input_tokens"],
            output_tokens=result["usage"]["output_tokens"],
        )
        return
    receipts = []
    stamp = datetime.fromisoformat(raw["started_at"]).timestamp()
    for path in (native.root / "session-receipts").glob("*.json"):
        receipt, _ = _read(path.parent, path.name)
        if receipt.get("init_ok") is True and receipt.get(
            "started", stamp + 1
        ) <= stamp < receipt.get("ended", stamp):
            receipts.append(path)
    if len(receipts) != 1 or closure["stage"] is None:
        raise BudgetExceeded("unknown host review needs its exact original terminal native scope")
    proof = dict(
        schema="top40-v16-closed-review-inference-v1",
        budget_binding=json.loads(service.ledger._clock_binding),
        request=request,
        stage=closure["stage"],
        stage_marker=closure["marker"],
        native_receipt=file_entry(receipts[0]),
        provider_records=file_entry(root / "events.jsonl"),
        previous_state=file_entry(saved),
        review_root=str(root),
        review_closure=result["closure"],
    )
    target = archive / ("unknown-" + request["id"] + ".json")
    if not target.exists():
        _write_once(archive, target.name, proof)
    service.ledger.quarantine_inference(request["id"], evidence=file_entry(target))


def reclaim_socket(path):
    if not path.exists() and not path.is_symlink():
        return
    before = path.lstat()
    if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid():
        raise BudgetExceeded("recovery may reclaim only an owned stale Unix relay socket")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(1)
        code = client.connect_ex(str(path))
    if code != errno.ECONNREFUSED:
        raise BudgetExceeded("the original relay is live or its closure is unknown")
    after = path.lstat()
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        raise BudgetExceeded("the original relay changed during recovery")
    path.unlink()


def validate_host_grant(service, team, number, state):
    service._current()
    grants = state.get("host_recovery_grants", [])
    if not grants:
        return 0
    if type(grants) is not list or len(grants) != 1:
        raise ValueError("only one canonical original-round host recovery is admissible")
    path = service.ledger.owned_artifact(grants[0], synthetic=service.synthetic)
    if path != service.root / "recoveries" / team / str(number) / "host-recovery.json":
        raise ValueError("the original host recovery must use its canonical durable publication")
    grant, _ = _read(path.parent, path.name)
    if (
        grant.get("schema") != "top40-v16-host-recovery-v1"
        or grant.get("binding") != service.context
        or (grant.get("team"), grant.get("round")) != (team, number)
        or grant.get("extra_attempts") != 1
        or grant.get("extra_active_seconds") != 0
        or grant.get("extra_configurations") != 0
        or grant.get("source_replacement_allowed") is not False
        or grant.get("authorized_status") != "between_segments"
    ):
        raise ValueError(
            "host recovery cannot supply new clocks, sources, teams or configuration capacity"
        )
    original_path = service.ledger.owned_artifact(
        grant["original_state"], synthetic=service.synthetic
    )
    original, _ = _read(original_path.parent, original_path.name)
    if (
        original.get("team") != team
        or original.get("sessions") != grant["original_sessions"]
        or original.get("attempts") != grant["prior_attempts"]
        or any(
            state.get("sessions", {}).get(role) != identity
            for role, identity in grant["original_sessions"].items()
        )
        or state.get("attempts", -1) < grant["prior_attempts"]
    ):
        raise ValueError("the same original native conversations and attempt counter must continue")
    snapshot_path = service.ledger.owned_artifact(grant["clock"], synthetic=service.synthetic)
    snapshot, _ = _read(snapshot_path.parent, snapshot_path.name)
    live_path = service.root / "native-clocks" / str(number) / (team + ".json")
    live, _ = _read(live_path.parent, live_path.name)
    if (
        snapshot.get("team") != team
        or snapshot.get("round") != "research"
        or snapshot.get("budget_seconds") != service.ledger.limits.round_seconds
        or live.get("revision", -1) < snapshot.get("revision", 0)
        or live.get("budget_seconds") != snapshot["budget_seconds"]
        or any(live.get(key) != snapshot.get(key) for key in ("schema", "team", "round"))
        or snapshot.get("open") is not None
        or live.get("segments", [])[: len(snapshot.get("segments", []))] != snapshot.get("segments")
        or live.get("credits", [])[: len(snapshot.get("credits", []))] != snapshot.get("credits")
    ):
        raise ValueError("the original observed research clock cannot be reset by recovery")
    if not service.synthetic:
        authority = service.ledger.owned_artifact(grant["closure"]["authority"], synthetic=False)
        release = load_release(service.release)
        request = _authority(authority, release, "recover_v14_original_operation")
        if any(
            request.get(key) != value
            for key, value in dict(team=team, round=number, operation="host", identity=None).items()
        ):
            raise PermissionError("the host recovery grant belongs to another original operation")
    return 1
