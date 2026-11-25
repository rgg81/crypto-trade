"""One V12 clock and ticket ledger, with development-only diagnostic checkpoints."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import time

from crypto_trade.tournament.v9.artifacts import canonical
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v10.budgets import ResearchLedger as SharedLedger

from .paths import private_root
from .plan import sha256
from .policy import ENGINE_POLICY


class ResearchLedger(SharedLedger):
    edition = "top40-v12"
    path_guard = staticmethod(private_root)
    engine_policy = ENGINE_POLICY

    @staticmethod
    def owned_artifact(entry, *, synthetic=False):
        from .release import artifact

        return artifact(entry, synthetic=synthetic)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        with self.transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS diagnostic_checkpoints("
                "team TEXT NOT NULL, round INTEGER NOT NULL, main TEXT NOT NULL, "
                "PRIMARY KEY(team,round))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS ticket_replays("
                "team TEXT, round INTEGER, identity TEXT, proof TEXT NOT NULL, "
                "consumed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(team,round,identity))"
            )

    @contextlib.contextmanager
    def transaction(self):
        began = time.monotonic()
        try:
            with super().transaction() as db:
                waited = time.monotonic() - began
                yield db
        except sqlite3.OperationalError:
            self._contention(began, "database_error")
            raise
        else:
            if waited > 0.05:
                self._contention(began, "waited")

    def _contention(self, began, status):
        path = self.path_guard(self.root / "database-contention.jsonl", synthetic=self.synthetic)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab") as stream:
            stream.write(
                canonical(
                    dict(
                        at=time.time(),
                        elapsed=time.monotonic() - began,
                        status=status,
                        automatic_retry=False,
                    )
                )
                + b"\n"
            )
            stream.flush()
            os.fsync(stream.fileno())

    def authorize_ticket_replay(self, team, number, identity, *, evidence):
        proof = json.loads(self.owned_artifact(evidence, synthetic=self.synthetic).read_text())
        if (
            proof.get("schema") != "top40-v12-ticket-replay-v1"
            or proof.get("budget_binding") != json.loads(self._clock_binding)
            or proof.get("team") != team
            or proof.get("round") != number
            or proof.get("identity") != identity
            or proof.get("host_fault") is not True
        ):
            raise ValueError("original ticket replay requires its exact witnessed host fault")
        with self.transaction() as db:
            row = self._row(db, team, number)
            ticket = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if (
                row["running"] is not None
                or row["closed"]
                or ticket is None
                or ticket["status"] not in ("begun", "failed")
            ):
                raise BudgetExceeded("only a stopped interrupted original ticket can be replayed")
            body = canonical(dict(evidence=evidence, original=dict(ticket))).decode()
            prior = db.execute(
                "SELECT * FROM ticket_replays WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if prior is not None:
                if prior["proof"] != body or prior["consumed"]:
                    raise BudgetExceeded("original ticket recovery is bounded to one replay")
                return
            db.execute(
                "INSERT INTO ticket_replays VALUES(?,?,?,?,0)", (team, number, identity, body)
            )

    def quarantine_inference(self, request_id, *, evidence):
        proof = json.loads(self.owned_artifact(evidence, synthetic=self.synthetic).read_text())
        if not proof.get("host_witness"):
            return super().quarantine_inference(request_id, evidence=evidence)
        from .recovery import require_closed

        witness = json.loads(
            self.owned_artifact(proof["host_witness"], synthetic=self.synthetic).read_text()
        )
        state = json.loads(
            self.owned_artifact(proof["previous_state"], synthetic=self.synthetic).read_text()
        )
        records = [
            json.loads(line)
            for line in self.owned_artifact(proof["provider_records"], synthetic=self.synthetic)
            .read_text()
            .splitlines()
        ]
        own = [row for row in records if row.get("id") == request_id]
        admissions = [row for row in own if row.get("event") == "request"]
        if any(
            row.get("usage") or row.get("usage_known") or row.get("event") == "completed"
            for row in own
        ):
            raise BudgetExceeded("known usage must settle on the original request")
        if (
            witness.get("schema") != "top40-v12-witnessed-host-closure-v1"
            or witness.get("release") != json.loads(self._clock_binding)["binding"]["release"]
            or witness.get("session_sha256") != hashlib.sha256(canonical(state)).hexdigest()
            or request_id not in witness.get("request_ids", [witness.get("request_id")])
            or witness.get("processes_closed") is not True
            or witness.get("usage_known") is not False
            or not witness.get("witness")
            or len(admissions) != 1
            or admissions[0].get("scope", {}).get("thread_id")
            not in state.get("sessions", {}).values()
        ):
            raise BudgetExceeded("original unknown usage requires its exact host closure witness")
        require_closed(witness["stage"])
        with self.transaction() as db:
            request = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if request is None or request["used"] is not None or request["status"] == "settled":
                raise BudgetExceeded("completed inference cannot be quarantined")
            row = self._row(db, request["team"], request["round"])
            if row["running"] is not None or dict(request) != proof["request"]:
                raise BudgetExceeded("host closure cannot change the original reservation")
            body = canonical(proof).decode()
            db.execute(
                "INSERT INTO usage_quarantines VALUES(?,?,?)",
                (request_id, body, hashlib.sha256(body.encode()).hexdigest()),
            )
            db.execute("UPDATE requests SET status='unknown' WHERE id=?", (request_id,))

    def checkpoint_main(self, team, number, identity):
        with self.transaction() as db:
            row = self._row(db, team, number)
            self._research(db, row)
            ticket = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if (
                ticket is None
                or ticket["kind"] not in ("main", "baseline")
                or ticket["status"] not in ("complete", "cached")
            ):
                raise BudgetExceeded("a checkpoint requires this round's completed candidate")
            old = db.execute(
                "SELECT main FROM diagnostic_checkpoints WHERE team=? AND round=?",
                (team, number),
            ).fetchone()
            if old is not None and old[0] != identity:
                raise BudgetExceeded("finish the existing diagnostic checkpoint first")
            db.execute(
                "INSERT OR IGNORE INTO diagnostic_checkpoints VALUES(?,?,?)",
                (team, number, identity),
            )

    def finish_checkpoint(self, team, number, identity):
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM tickets WHERE status='begun'").fetchone():
                raise BudgetExceeded("unfinished diagnostics require reconciliation")
            db.execute(
                "DELETE FROM diagnostic_checkpoints WHERE team=? AND round=? AND main=?",
                (team, number, identity),
            )

    def diagnostic_main(self, team, number):
        with self.transaction() as db:
            row = self._row(db, team, number)
            checkpoint = db.execute(
                "SELECT main FROM diagnostic_checkpoints WHERE team=? AND round=?",
                (team, number),
            ).fetchone()
            return (
                row["main"]
                if row["main"] is not None
                else (checkpoint[0] if checkpoint is not None else None)
            )

    def begin_configuration(self, team, number, identity, kind):
        sha256(identity)
        if kind not in ("baseline", "main", "robustness", "ablation"):
            raise ValueError("unknown evaluation category")
        with self.transaction() as db:
            row = self._row(db, team, number)
            if (
                row["closed"]
                or db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone()
            ):
                raise BudgetExceeded("research and diagnostics are frozen")
            if kind in ("baseline", "main"):
                self._research(db, row)
                if db.execute(
                    "SELECT 1 FROM diagnostic_checkpoints WHERE team=? AND round=?",
                    (team, number),
                ).fetchone():
                    raise BudgetExceeded("finish the diagnostic checkpoint before revising")
            elif (
                row["main"] is None
                and db.execute(
                    "SELECT 1 FROM diagnostic_checkpoints WHERE team=? AND round=?",
                    (team, number),
                ).fetchone()
                is None
            ):
                raise BudgetExceeded("diagnostics require an immutable checkpoint or final main")
            old = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if old is not None:
                if old["status"] not in ("complete", "cached"):
                    replay = db.execute(
                        "SELECT * FROM ticket_replays WHERE team=? AND round=? AND identity=?",
                        (team, number, identity),
                    ).fetchone()
                    if replay is None or replay["consumed"] or old["kind"] != kind:
                        raise BudgetExceeded("unfinished or failed evaluation needs reconciliation")
                    if (
                        db.execute(
                            "SELECT 1 FROM tickets WHERE status='begun' "
                            "AND NOT(team=? AND round=? AND identity=?)",
                            (team, number, identity),
                        ).fetchone()
                        or db.execute(
                            "SELECT 1 FROM rounds WHERE running IS NOT NULL "
                            "AND (team!=? OR number!=?)",
                            (team, number),
                        ).fetchone()
                    ):
                        raise BudgetExceeded("the single CPU evaluation slot is occupied")
                    proof = json.loads(replay["proof"])
                    self.owned_artifact(proof["evidence"], synthetic=self.synthetic)
                    db.execute(
                        "UPDATE ticket_replays SET consumed=1 "
                        "WHERE team=? AND round=? AND identity=?",
                        (team, number, identity),
                    )
                    db.execute(
                        "UPDATE tickets SET status='begun' WHERE team=? AND round=? AND identity=?",
                        (team, number, identity),
                    )
                    return dict(old) | dict(status="begun")
                return dict(old)
            prior = db.execute(
                "SELECT result_sha256 FROM tickets WHERE team=? AND identity=? "
                "AND status IN ('complete','cached')",
                (team, identity),
            ).fetchone()
            total = db.execute(
                "SELECT count(DISTINCT identity) FROM tickets WHERE team=?", (team,)
            ).fetchone()[0]
            if prior is None and total + 1 + (6 if kind in ("baseline", "main") else 0) > (
                self.limits.configurations
            ):
                raise BudgetExceeded("24-ticket budget must retain six final diagnostic tickets")
            if (
                db.execute(
                    "SELECT 1 FROM rounds WHERE running IS NOT NULL AND (team!=? OR number!=?)",
                    (team, number),
                ).fetchone()
                or db.execute("SELECT 1 FROM tickets WHERE status='begun'").fetchone()
            ):
                raise BudgetExceeded("the single CPU evaluation slot is occupied")
            status, result = ("cached", prior[0]) if prior else ("begun", None)
            db.execute(
                "INSERT INTO tickets VALUES(?,?,?,?,?,?)",
                (team, number, identity, kind, status, result),
            )
            return dict(identity=identity, kind=kind, status=status, result_sha256=result)

    def selection_info(self, team, number):
        return None

    def selection_version(self, team, number):
        return 0

    def grant_selection(self, *args, **kwargs):
        raise PermissionError("V12 checkpoints are declared before research, never recovery grants")

    def authorize_selection(self, *args, **kwargs):
        raise PermissionError("V12 does not reopen completed research")
