"""Closed actor recovery; unknown charges stay fully reserved in their original ledger."""

from __future__ import annotations

import errno
import json
import os
import socket
import stat
from pathlib import Path

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.clock import BudgetClock

from .service import file_entry


def require_closed(stage):
    needle = os.fsencode(str(stage))
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if needle in path.read_bytes():
                raise BudgetExceeded("an owned stage process is still alive")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue


def reclaim_socket(path):
    """Caller holds the coordinator lease; reclaim only an owned, refused Unix socket."""
    if not path.exists() and not path.is_symlink():
        return
    before = path.lstat()
    if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid():
        raise BudgetExceeded("stale relay path is not an owned socket")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(1)
        code = client.connect_ex(str(path))
    if code != errno.ECONNREFUSED:
        raise BudgetExceeded("relay is live or its closure cannot be established")
    after = path.lstat()
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        raise BudgetExceeded("relay socket changed during recovery")
    path.unlink()


def recover(coordinator, spec):
    service = coordinator.service
    core = service.organizer.ledger
    path = service.root / "sessions" / (spec.team + ".json")
    if not path.exists():
        return
    state = json.loads(path.read_bytes())
    if state["status"] not in (
        "inference_admission_refused",
        "usage_reconciliation_required",
        "organizer_recovery_required",
        "recovery_required",
        "running",
    ):
        return
    require_closed(spec.stage)
    with core.transaction() as db:
        running = core._row(db, spec.team, service.number)["running"]
    witness = service.organizer._path("host-closures", spec.team, str(service.number) + ".json")
    host_crash = running is not None or (
        witness.exists() and json.loads(witness.read_text()).get("session_sha256") == digest(state)
    )
    if host_crash:
        witnessed_stop(coordinator, spec, state, path)
    with core.transaction() as db:
        row = dict(core._row(db, spec.team, service.number))
        if row["running"] is not None or row["closed"] or row["main"] is not None:
            raise BudgetExceeded("recovery requires a stopped unfinished round")
        unresolved = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM requests WHERE team=? AND status!='settled'", (spec.team,)
            )
            if r["id"] not in core._quarantined(db, spec.team)
        ]
    clock = BudgetClock(
        coordinator._clock_path(spec),
        team=spec.team,
        round_id="research",
        budget_seconds=coordinator.budget_seconds,
        policy=coordinator.policy,
    )
    archive = service.organizer._path("recoveries", spec.team, str(service.number))
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    saved = archive / ("state-" + digest(state) + ".json")
    if not saved.exists():
        atomic_json(saved, state)
    if clock.open_segment is not None:
        if row["last_time"] is None:
            raise BudgetExceeded("the old actor has no observed stop time")
        closed = (
            clock.recover(row["last_time"])
            if host_crash
            else clock.end_segment(
                row["last_time"],
                stall_seconds=clock.open_segment.stall_s,
                suspend_seconds=clock.open_segment.suspend_s,
            )
        )
    # A crash may commit the clock close before mirroring its credit into the ledger.
    if clock.segments:
        closed = clock.segments[-1]
        if closed.ended != row["last_time"]:
            raise BudgetExceeded("the closed native segment differs from the witnessed ledger stop")
        coordinator._credit(spec.team, clock, closed.segment_id)
    for request in unresolved:
        matches = []
        old_round = service.organizer._path("inner", "rounds", str(request["round"]))
        for log in old_round.rglob("*.inference.jsonl"):
            records = [json.loads(line) for line in log.read_text().splitlines()]
            if any(r.get("id") == request["id"] for r in records):
                matches.append((log, records))
        if len(matches) != 1:
            raise BudgetExceeded("original inference records are missing or ambiguous")
        log, records = matches[0]
        own = [r for r in records if r.get("id") == request["id"]]
        known = [r for r in own if r.get("usage")]
        if known:
            usages = {(r["usage"]["input_tokens"], r["usage"]["output_tokens"]) for r in known}
            if len(usages) != 1:
                raise BudgetExceeded("original usage records conflict")
            inputs, outputs = usages.pop()
            core.settle_inference(request["id"], input_tokens=inputs, output_tokens=outputs)
            continue
        receipt = (
            log.parent.parent
            / "session-receipts"
            / (log.name.removesuffix(".inference.jsonl") + ".json")
        )
        evidence = archive / ("unknown-" + request["id"] + ".json")
        if not evidence.exists():
            atomic_json(
                evidence,
                dict(
                    schema="top40-v12-closed-inference-v1",
                    owned_processes_reaped=True,
                    request=request,
                    native_receipt=file_entry(receipt) if receipt.exists() else None,
                    host_witness=_missing_receipt_witness(service, spec, state, request)
                    if not receipt.exists()
                    else None,
                    provider_records=file_entry(log),
                    previous_state=file_entry(saved),
                ),
            )
        core.quarantine_inference(request["id"], evidence=file_entry(evidence))
    held = service.ledger.status(spec.team)
    if held["tokens_reserved_active"] or held["inference_overrun"]:
        raise BudgetExceeded("unresolved active usage prevents recovery")
    reclaim_socket(spec.stage / "model.sock")
    state["status"] = "between_segments"
    state["message"] += (
        " Organizer recovery: the old native process and its transient command/session/cell "
        "handles are gone. Continue this same thread from your own saved files. Existing time, "
        "tickets and all known/unknown usage are preserved; unknown charges remain fully held. "
        "Use t12 budget and finish implementation, evaluation and your chosen main within the "
        "remaining active round time. Do not repeat completed work or resume old process handles."
    )
    state.setdefault("recoveries", []).append(file_entry(saved))
    atomic_json(path, state)


def _missing_receipt_witness(service, spec, state, request):
    from .release import artifact

    path = service.organizer._path("host-closures", spec.team, str(service.number) + ".json")
    entry = file_entry(path)
    proof = json.loads(artifact(entry, synthetic=service.synthetic).read_text())
    if (
        proof.get("schema") != "top40-v12-witnessed-host-closure-v1"
        or proof.get("release") != service.organizer.release.identity
        or proof.get("stage") != str(spec.stage)
        or proof.get("session_sha256") != digest(state)
        or request["id"] not in proof.get("request_ids", [proof.get("request_id")])
        or proof.get("processes_closed") is not True
        or proof.get("usage_known") is not False
        or not proof.get("witness")
    ):
        raise BudgetExceeded("missing native receipt requires a release-bound host witness")
    require_closed(spec.stage)
    return entry


def witnessed_stop(coordinator, spec, state, state_path):
    from .release import artifact

    service = coordinator.service
    core = service.organizer.ledger
    proof_path = service.organizer._path("host-closures", spec.team, str(service.number) + ".json")
    proof = json.loads(artifact(file_entry(proof_path), synthetic=service.synthetic).read_text())
    require_closed(spec.stage)
    if (
        proof.get("schema") != "top40-v12-witnessed-host-closure-v1"
        or proof.get("release") != service.organizer.release.identity
        or proof.get("stage") != str(spec.stage)
        or proof.get("session_sha256") != digest(state)
        or proof.get("processes_closed") is not True
        or not proof.get("witness")
        or type(proof.get("stopped_at")) not in (int, float)
    ):
        raise BudgetExceeded("a running crash requires its exact witnessed host closure")
    archive = service.organizer._path("recoveries", spec.team, str(service.number))
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    saved = archive / ("running-state-" + digest(state) + ".json")
    if not saved.exists():
        atomic_json(saved, state)
    # Charge the original segment once; the existing clock API retains verified outage credits.
    core.stop(spec.team, service.number, ended_at=proof["stopped_at"])


def publish_exact(path, writer):
    """Recovery may complete missing output; it may never rewrite completed evidence."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix=".publication-", dir=path.parent) as temporary:
        staged = Path(temporary) / path.name
        writer(staged)
        if path.exists():
            if path.is_symlink() or path.read_bytes() != staged.read_bytes():
                raise ValueError("replay changed already published evidence")
        else:
            staged.rename(path)


def permit_publication_replay(service, target, attempt, *, consume=False):
    from .release import artifact

    root = service._path("recoveries", "publication", target.parent.name, target.name)
    request_path = root / "authorization.json"
    if not request_path.exists():
        return False
    request = json.loads(
        artifact(file_entry(request_path), synthetic=service.release.synthetic).read_text()
    )
    original = json.loads(
        artifact(request["original_result"], synthetic=service.release.synthetic).read_text()
    )
    artifact(request["original_attempt"], synthetic=service.release.synthetic)
    artifact(request["original_authority"], synthetic=service.release.synthetic)
    if (
        request.get("schema") != "top40-v12-publication-recovery-v1"
        or request.get("release") != service.release.identity
        or request.get("target") != str(target)
        or request.get("host_fault") is not True
        or original.get("status") != "organizer_incident"
        or file_entry(attempt)["sha256"] != request["original_attempt"]["sha256"]
        or file_entry(target)["sha256"] != request["original_result"]["sha256"]
    ):
        raise ValueError("publication recovery changed the original attempt identity")
    marker = root / "consumed.json"
    if marker.exists():
        raise BudgetExceeded("publication recovery is bounded to one original replay")
    if consume:
        atomic_json(
            marker, dict(release=service.release.identity, authorization=file_entry(request_path))
        )
        service._publication_recovery_active = True
    return True


def finalize(coordinator, spec):
    """Finish host diagnostics after freeze without readmitting a participant actor."""
    service = coordinator.service
    coordinator._authorize(spec)
    require_closed(spec.stage)
    with service.ledger.transaction() as db:
        row = dict(service.organizer.ledger._row(db, spec.team, service.number))
    held = service.ledger.status(spec.team)
    if row["running"] is not None or row["main"] is None or held["tokens_reserved_active"]:
        raise BudgetExceeded("finalization requires a stopped frozen main and reconciled usage")
    path = service.root / "sessions" / (spec.team + ".json")
    state = json.loads(path.read_text())
    if state.get("main") is not None and state["main"] != row["main"]:
        raise ValueError("native frozen main differs from the original ledger")
    # Completed main/check/diagnostic receipts are verified and reused by the canonical service.
    service.result(spec.team, row["main"])
    candidate = service.organizer._candidate(spec.team, service.number)
    if candidate["identity"] != row["main"]:
        raise ValueError("the original frozen candidate differs from its ledger")
    return coordinator._frozen_checks(spec.team, held, state, path)
