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
    ):
        return
    require_closed(spec.stage)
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
        closed = clock.end_segment(
            row["last_time"],
            stall_seconds=clock.open_segment.stall_s,
            suspend_seconds=clock.open_segment.suspend_s,
        )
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
                    schema="top40-v10-closed-inference-v1",
                    owned_processes_reaped=True,
                    request=request,
                    native_receipt=file_entry(receipt),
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
        "Use t10 budget and finish implementation, evaluation and your chosen main within the "
        "remaining active round time. Do not repeat completed work or resume old process handles."
    )
    state.setdefault("recoveries", []).append(file_entry(saved))
    atomic_json(path, state)
