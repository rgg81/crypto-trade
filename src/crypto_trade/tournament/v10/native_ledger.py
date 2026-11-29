"""Round-bound native relay adapter over the single authoritative edition ledger."""

from __future__ import annotations

import re
import uuid

from crypto_trade.tournament.v9.artifacts import canonical
from crypto_trade.tournament.v9.budgets import (
    BudgetExceeded,
    InferenceAdmissionRefused,
    InferenceContext,
    InferenceContextPressure,
    InferenceRoleClosed,
)
from crypto_trade.tournament.v9.budgets import (
    ResearchLedger as NativeProtocol,
)


class NativeLedger:
    # These protocol operations use the same durable actor and bounded transport semantics.
    _inference_context = NativeProtocol._inference_context
    inference_context = NativeProtocol.inference_context
    handoff = NativeProtocol.handoff
    admit_request = NativeProtocol.admit_request

    def __init__(self, core, number):
        if type(number) is not int or not 1 <= number <= core.limits.rounds:
            raise ValueError("native ledger requires a frozen research round")
        self.core, self.number = core, number
        self.path, self.now, self.limits = core.path, core.now, core.limits
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS handoffs(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, team TEXT NOT NULL,
                    role TEXT NOT NULL, message TEXT NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS actor_rounds(
                    team TEXT NOT NULL, round INTEGER NOT NULL, epoch INTEGER NOT NULL,
                    PRIMARY KEY(team,round));
                CREATE TABLE IF NOT EXISTS context_maintenance(
                    team TEXT NOT NULL, role TEXT NOT NULL, handoff_seq INTEGER NOT NULL,
                    thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                    refused_request_id TEXT NOT NULL UNIQUE, input_bound INTEGER NOT NULL,
                    remaining_tokens INTEGER NOT NULL,
                    PRIMARY KEY(team,role,handoff_seq,thread_id));
                CREATE TABLE IF NOT EXISTS service_usage(
                    team TEXT PRIMARY KEY, requests INTEGER NOT NULL, bytes INTEGER NOT NULL,
                    tokens REAL NOT NULL, last REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS registrations(
                    team TEXT NOT NULL, round INTEGER NOT NULL, specification TEXT NOT NULL,
                    PRIMARY KEY(team,round));
                CREATE VIEW IF NOT EXISTS teams AS
                    SELECT r.team,r.number,r.running,r.main,r.closed,r.last_time,
                        r.seconds AS round_seconds,
                        (SELECT coalesce(sum(seconds),0) FROM credits x
                            WHERE x.team=r.team AND x.round=r.number) AS round_credit,
                        (r.closed OR r.main IS NOT NULL OR EXISTS(
                            SELECT 1 FROM metadata WHERE key='research_closed')) AS frozen,
                        (SELECT coalesce(sum(seconds),0) FROM rounds x
                            WHERE x.team=r.team) AS seconds,
                        (SELECT coalesce(sum(seconds),0) FROM credits x
                            WHERE x.team=r.team) AS credit,
                        (SELECT coalesce(sum(used),0) FROM requests x
                            WHERE x.team=r.team) AS tokens
                    FROM rounds r WHERE r.number=(
                        SELECT max(number) FROM rounds x WHERE x.team=r.team);
            """)

    def transaction(self):
        return self.core.transaction()

    def _team(self, db, team):
        self.core._row(db, team, self.number)
        row = db.execute("SELECT * FROM teams WHERE team=?", (team,)).fetchone()
        if row is None or row["number"] != self.number:
            raise InferenceRoleClosed("native actor belongs to a closed research round")
        epoch = db.execute(
            "SELECT epoch FROM actor_rounds WHERE team=? AND round=?", (team, self.number)
        ).fetchone()
        if epoch is None:
            # An explicit new epoch prevents a previous round's actor from regaining authority.
            cursor = db.execute(
                "INSERT INTO handoffs(team,role,message,consumed) VALUES(?,'researcher','',1)",
                (team,),
            )
            db.execute(
                "INSERT INTO actor_rounds VALUES(?,?,?)", (team, self.number, cursor.lastrowid)
            )
        return row

    def _research(self, row):
        now = self.core._stamp()
        if row["running"] is not None and row["running"] > now:
            raise BudgetExceeded("host clock moved backwards")
        elapsed = (
            row["seconds"]
            - row["credit"]
            + (now - row["running"] if row["running"] is not None else 0)
        )
        round_elapsed = (
            row["round_seconds"]
            - row["round_credit"]
            + (now - row["running"] if row["running"] is not None else 0)
        )
        if (
            row["frozen"]
            or elapsed >= self.limits.active_seconds
            or round_elapsed >= self.limits.round_seconds
        ):
            raise BudgetExceeded("cumulative research is frozen or exhausted")

    def take_handoff(self, team):
        with self.transaction() as db:
            self._team(db, team)
            epoch = db.execute(
                "SELECT epoch FROM actor_rounds WHERE team=? AND round=?", (team, self.number)
            ).fetchone()[0]
            row = db.execute(
                "SELECT * FROM handoffs WHERE team=? AND seq>=? AND consumed=0 "
                "ORDER BY seq LIMIT 1",
                (team, epoch),
            ).fetchone()
            if row is None:
                return None
            db.execute("UPDATE handoffs SET consumed=1 WHERE seq=?", (row["seq"],))
            return dict(row)

    def relay_requests(self, db, team):
        return [
            dict(
                id=r["id"],
                team=r["team"],
                reserved=r["reserved"],
                usage=r["used"],
                status=(
                    "reserved"
                    if r["status"] != "settled"
                    else "overrun"
                    if r["used"] > r["reserved"]
                    else "complete"
                ),
            )
            for r in db.execute("SELECT * FROM requests WHERE team=? ORDER BY rowid", (team,))
        ]

    def _inference_resources(self, db, team):
        rows = self.relay_requests(db, team)
        quarantined = self.core._quarantined(db, team)
        total = sum(r["reserved"] for r in rows if r["status"] == "reserved")
        held = sum(r["reserved"] for r in rows if r["id"] in quarantined)
        return dict(
            total=total,
            active=total - held,
            held=held,
            held_ids=frozenset(quarantined),
            overrun=any(r["status"] == "overrun" for r in rows),
        )

    def admit_inference(
        self,
        team,
        request_id,
        *,
        input_bound,
        maximum_output,
        context,
        maintenance_scope=None,
        prepare_input=None,
    ):
        if (
            not isinstance(request_id, str)
            or not 0 < len(request_id) <= 128
            or any(type(v) is not int or v < 0 for v in (input_bound, maximum_output))
            or maximum_output == 0
            or type(context) is not InferenceContext
            or context.team != team
            or (prepare_input is not None and not callable(prepare_input))
        ):
            raise ValueError("bounded host inference admission required")
        if maintenance_scope is not None:
            if (
                type(maintenance_scope) is not dict
                or set(maintenance_scope) != {"thread_id", "turn_id", "compaction"}
                or maintenance_scope["compaction"] is not False
                or not re.fullmatch(r"[0-9a-f]{32}", request_id)
            ):
                raise ValueError("maintenance requires an exact ordinary native scope")
            for key in ("thread_id", "turn_id"):
                value = maintenance_scope[key]
                if type(value) is not str or str(uuid.UUID(value)) != value:
                    raise ValueError("canonical native scope identities required")
        pressure = None
        with self.transaction() as db:
            self._team(db, team)
            used, held, unknown = self.core._resources(db, team)
            remaining = (
                None if self.limits.tokens is None else max(0, self.limits.tokens - used - held)
            )

            def refuse(reason):
                raise InferenceAdmissionRefused(reason, remaining_tokens=remaining)

            if self._inference_resources(db, team)["overrun"]:
                refuse("reservation_overrun")
            try:
                self.core._research(db, self.core._row(db, team, self.number))
            except BudgetExceeded:
                refuse("research_closed")
            if self._inference_context(db, team, context.role) != context:
                raise InferenceRoleClosed("native actor's round or handoff epoch is closed")
            if self._inference_resources(db, team)["active"]:
                # Reclaim stale pending inference from a previous failed attempt
                # so a retry after a provider error can proceed. Only native relay
                # reservations (32 lowercase hex) are stale candidates: an organizer
                # review reservation uses a prefixed identifier and is legitimately
                # in flight while the participant keeps running, so deleting it would
                # make the review settle against a vanished admission.
                db.execute(
                    "DELETE FROM requests WHERE team = ? AND round = ? AND status != 'settled'"
                    " AND length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'",
                    (team, self.number),
                )
                # Reclaiming stale native retries must not admit a parallel request over a fresh
                # in-flight reservation: after the reclaim, any still-open non-review reservation
                # blocks a second concurrent admission. Review reservations (prefixed) do not block.
                if db.execute(
                    "SELECT 1 FROM requests WHERE team = ? AND round = ? AND status != 'settled'"
                    " AND id NOT LIKE '%-review-%'",
                    (team, self.number),
                ).fetchone():
                    refuse("outstanding_usage")
            if db.execute("SELECT 1 FROM requests WHERE id=?", (request_id,)).fetchone():
                raise ValueError("an admitted inference identity cannot be issued twice")
            if prepare_input is not None:
                input_bound = prepare_input(
                    dict(
                        settled_used=used,
                        reserved_before=held,
                        remaining_before=remaining,
                        limit=self.limits.tokens,
                    )
                )
                if type(input_bound) is not int or input_bound < 0:
                    raise ValueError("prepared input bound must be a nonnegative integer")
            reason = (
                "input_bound_exceeds_remaining"
                if remaining is not None and remaining <= input_bound
                else "output_headroom_exceeds_remaining"
                if remaining is not None and input_bound + maximum_output > remaining
                else None
            )
            if reason:
                changed = (
                    maintenance_scope is not None
                    and db.execute(
                        "INSERT OR IGNORE INTO context_maintenance VALUES(?,?,?,?,?,?,?,?)",
                        (
                            team,
                            context.role,
                            context.handoff_seq,
                            maintenance_scope["thread_id"],
                            maintenance_scope["turn_id"],
                            request_id,
                            input_bound,
                            remaining,
                        ),
                    ).rowcount
                )
                if not changed:
                    refuse(reason)
                pressure = InferenceContextPressure(reason, remaining_tokens=remaining)
            else:
                db.execute(
                    "INSERT INTO requests VALUES(?,?,?,?,NULL,'pending')",
                    (request_id, team, self.number, input_bound + maximum_output),
                )
        # The one-use context-maintenance claim must survive the refusal and a host crash.
        if pressure is not None:
            raise pressure
        return maximum_output

    def reconcile_inference(self, request_id, *, input_tokens, output_tokens):
        self.core.settle_inference(
            request_id, input_tokens=input_tokens, output_tokens=output_tokens
        )
        with self.transaction() as db:
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row["used"] > row["reserved"]:
                raise BudgetExceeded("actual provider overrun recorded; native research parked")

    def status(self, team):
        with self.transaction() as db:
            row = self._team(db, team)
            used, held, unknown = self.core._resources(db, team)
            return dict(
                team=team,
                round=self.number,
                running=row["running"] is not None,
                frozen=bool(row["frozen"]),
                main=row["main"],
                active_seconds=self.core._seconds(db, team),
                round_active_seconds=self.core._round_seconds(
                    db, self.core._row(db, team, self.number)
                ),
                round_active_seconds_limit=self.limits.round_seconds,
                tokens_used=used,
                tokens_reserved=held,
                tokens_reserved_active=self._inference_resources(db, team)["active"],
                tokens_quarantined_unknown=self._inference_resources(db, team)["held"],
                inference_overrun=self.core._overrun(db, team),
                unknown_usage=unknown,
                token_limit=self.limits.tokens,
                active_seconds_limit=self.limits.active_seconds,
                preregistered=db.execute(
                    "SELECT 1 FROM registrations WHERE team=? AND round=?", (team, self.number)
                ).fetchone()
                is not None,
                configurations_used=db.execute(
                    "SELECT count(*) FROM tickets WHERE team=?", (team,)
                ).fetchone()[0],
                configuration_limit=self.limits.configurations,
            )

    def preregister(self, team, specification):
        from crypto_trade.tournament.v9.platform import validate_preregistration

        validate_preregistration(specification)
        body = canonical(specification).decode()
        with self.transaction() as db:
            self._team(db, team)
            self.core._research(db, self.core._row(db, team, self.number))
            if db.execute(
                "SELECT 1 FROM tickets WHERE team=? AND round=?", (team, self.number)
            ).fetchone():
                raise BudgetExceeded("preregistration must precede performance feedback")
            old = db.execute(
                "SELECT specification FROM registrations WHERE team=? AND round=?",
                (team, self.number),
            ).fetchone()
            if old is not None and old[0] != body:
                raise ValueError("preregistration is immutable")
            db.execute(
                "INSERT OR IGNORE INTO registrations VALUES(?,?,?)", (team, self.number, body)
            )

    def registration(self, team):
        import json

        with self.transaction() as db:
            self._team(db, team)
            row = db.execute(
                "SELECT specification FROM registrations WHERE team=? AND round=?",
                (team, self.number),
            ).fetchone()
            return None if row is None else json.loads(row[0])

    def start(self, team, *, started_at=None):
        return self.core.start(team, self.number, started_at=started_at)

    def prepare(self, team):
        return self.core.prepare_round(team, self.number)

    def clock_credit_snapshot(self, team, segment):
        with self.transaction() as db:
            row = self._team(db, team)
            owner = dict(running=row["running"], last_stopped=row["last_time"])
            rows = [
                dict(id=r["id"], credited_seconds=r["seconds"], reason=r["reason"])
                for r in db.execute(
                    "SELECT * FROM credits WHERE team=? AND round=? ORDER BY rowid",
                    (team, self.number),
                )
                if r["id"] == segment or r["id"].startswith(segment + ":")
            ]
            return owner, rows

    def stop(self, team, *, ended_at=None):
        return self.core.stop(team, self.number, ended_at=ended_at)

    def credit_incident(self, team, incident, seconds, reason):
        return self.core.credit_incident(team, self.number, incident, seconds, reason)
