"""The status file of a paper desk: what Task 36's watchdog reads (spec §10; Task 34; fix round 2,
minor 7: moved out of ``desk/engine.py``).

``status.json`` is merged per job (``records.update_status``): the tick owns the top-level keys
(``write_tick``), the decision job ``decide`` (``write_decide``), the proof ``proof``
(``parity.record_proof``), a cut-short path parity ``path``; ``timings`` holds one entry per job.
Every failure is written by ``write_failure`` under the job's lock.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pandas as pd

from crypto_trade.tournament.v8.desk import parity, records
from crypto_trade.tournament.v8.desk.ledger import AppendInvarianceError
from crypto_trade.tournament.v8.desk.manifest import (
    DESK_MEMBER,
    DecisionParityError,
    HistoricalParityError,
    PathParityError,
)
from crypto_trade.tournament.v8.desk.paper import HOUR, WATERMARK, Desk
from crypto_trade.tournament.v8.desk.parity import BROKEN, ParityReport
from crypto_trade.tournament.v8.store import CausalStore

TICKED, WAITING, IDLE, DECIDED, REFUSED, TRANSIENT, DEPLOYED = (
    "TICKED",
    "WAITING",
    "IDLE",
    "DECIDED",
    "REFUSED",
    "TRANSIENT",
    "DEPLOYED",
)


def equity(desk: Desk, hourly: pd.DataFrame) -> dict[str, float]:
    """Each member's and the desk's latest mark (its share of the capital before the first)."""

    out = {}
    for member in desk.members:
        rows = hourly[hourly["member"] == member].sort_values("time")
        out[member] = (
            desk.config(member).initial_equity if rows.empty else float(rows["equity"].iloc[-1])
        )
    out[DESK_MEMBER] = math.fsum(out[member] for member in desk.members)
    return out


def write_tick(
    desk: Desk,
    report: Any,
    ledgers: Mapping[str, pd.DataFrame],
    detector: Mapping[str, Any],
    recorded: Mapping[str, Any] | None,
    store: CausalStore,
) -> None:
    """``status.json`` after a tick: its state and exit code, the checkpoint, the lag behind the
    watermark, both parities, its incidents, the detector's health, what each member holds and
    its equity, every adopted delisting exit a member still holds (``exits``: ``due`` once its hour
    is processed -- DELIST-PENDING) and every adopted termination, and the tick's timings."""

    checkpoint = desk.checkpoint()
    horizon = (report.now - WATERMARK).floor("h")
    states = checkpoint.engine_states()
    held = {member: sorted(state.holdings) for member, state in states.items()}
    exits = []
    for row in ledgers["exits"].itertuples(index=False):
        holders = sorted(member for member, symbols in held.items() if row.symbol in symbols)
        if holders:
            exits.append(
                {
                    "notice_id": row.notice_id,
                    "symbol": row.symbol,
                    "exit_time": records.iso(row.exit_time),
                    "late": bool(row.late),
                    "due": bool(row.exit_time < checkpoint.time),
                    "held_by": holders,
                }
            )
    terminations = [
        {
            "symbol": row.symbol,
            "last_real_bar": records.iso(row.last_real_bar),
            "exec_time": records.iso(row.exec_time),
            "done": bool(row.exec_time < checkpoint.time),
        }
        for row in ledgers["terminations"].itertuples(index=False)
    ]
    records.update_status(
        desk.root,
        {
            "desk": desk.spec.name,
            "construction": desk.spec.construction,
            "members": list(desk.members),
            "vetoed": sorted(desk.vetoes),
            "state": report.state,
            "exit_code": report.exit_code,
            "checked_at": records.iso(report.now),
            "error": None,
            "checkpoint": {
                "time": records.iso(checkpoint.time),
                "seq": checkpoint.seq,
                "hash": checkpoint.hash,
                "now": records.iso(checkpoint.now),
            },
            "processed": {
                "from": records.iso(report.start),
                "to": records.iso(report.end),
                "hours": report.hours,
            },
            "lag_hours": max(0, int((horizon - checkpoint.time) // HOUR)),
            "waiting": report.waiting,
            "incidents": [dict(item) for item in report.incidents],
            "parity": {
                "path": report.path.as_dict(),
                "decision": dict(recorded)
                if recorded is not None
                else ParityReport(
                    parity.DECISION, parity.UNVERIFIED, None, "no proof yet"
                ).as_dict(),
            },
            "detector": dict(detector),
            "store": {"id": store.id, "end": records.iso(store.end)},
            "held": held,
            "deferred": {member: dict(state.deferred) for member, state in states.items()},
            "exits": exits,
            "terminations": terminations,
            "equity": equity(desk, ledgers["hourly"]),
            "dropped_residue": report.dropped_residue,
            "timings": {"tick": {"at": records.iso(report.now), **dict(report.timings)}},
        },
    )


def write_failure(desk_root: Path, now: pd.Timestamp, error: BaseException, *, job: str) -> None:
    """The status of a job that did not commit: REFUSED (exit 3) or TRANSIENT (exit 2), the
    error, and the parity it broke, if any; the rest of the last status is kept. A tick's failure
    is the top-level state; any other job's (``decide``, ``bridge``, ``path``, ``proof``) is its own
    key, never the tick's (fix round 2, minor 6). A directory that holds no deployed desk gets
    nothing."""

    if not (Path(desk_root) / records.DESK_FILE).is_file():
        return
    code = getattr(error, "exit_code", 3)
    state = TRANSIENT if code == 2 else REFUSED
    status = records.read_status(desk_root)
    failure = {"type": type(error).__name__, "message": str(error)[:2000], "job": job}
    fields: dict[str, Any] = {}
    if job == "tick":
        fields.update(
            {
                "state": state,
                "exit_code": code,
                "checked_at": records.iso(now),
                "incidents": [],
                "error": failure,
            }
        )
    else:
        fields[job] = {
            **(status.get(job) or {}),
            "state": state,
            "exit_code": code,
            "checked_at": records.iso(now),
            "error": failure,
        }
    broken = None
    if isinstance(error, PathParityError | HistoricalParityError | AppendInvarianceError):
        broken = parity.PATH
    elif isinstance(error, DecisionParityError) and not error.operational:
        broken = parity.DECISION
    if broken is not None:
        fields["parity"] = {
            **(status.get("parity") or {}),
            broken: ParityReport(broken, BROKEN, None, str(error)[:2000]).as_dict(),
        }
    records.update_status(desk_root, fields)


def write_decide(desk: Desk, report: Any, *, seconds: float) -> None:
    """The decision job's lines of the status file (``engine.DecideReport``): its state, exit code,
    decisions, incidents and why it waits; the decision parity in force; its timing."""

    recorded = parity.read_decision(desk)
    records.update_status(
        desk.root,
        {
            "decide": {
                "state": report.state,
                "checked_at": records.iso(report.now),
                "exit_code": report.exit_code,
                "decisions": [
                    {"member": m, "monday": records.iso(t), "status": s}
                    for m, t, s in report.decisions
                ],
                "incidents": list(report.incidents),
                "waiting": report.waiting,
                "error": None,
            },
            "parity": {
                **(records.read_status(desk.root).get("parity") or {}),
                "decision": recorded
                or ParityReport(parity.DECISION, parity.UNVERIFIED, None, "no proof yet").as_dict(),
            },
            "timings": {
                "decide": {
                    "at": records.iso(report.now),
                    "seconds": seconds,
                    "replays": dict(report.replays),
                }
            },
        },
    )


__all__ = [
    "DECIDED",
    "DEPLOYED",
    "IDLE",
    "REFUSED",
    "TICKED",
    "TRANSIENT",
    "WAITING",
    "equity",
    "write_decide",
    "write_failure",
    "write_tick",
]
