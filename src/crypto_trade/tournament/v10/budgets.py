"""One durable edition ledger: rounds never reset time, tokens, tickets or unknown usage."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import math
import sqlite3
import time
from pathlib import Path

from crypto_trade.tournament.v9.artifacts import canonical, digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded

from .paths import private_root
from .plan import sha256
from .policy import ENGINE_POLICY
from .search import summarize_search

CATEGORIES = dict(baseline=1, main=5, robustness=4, ablation=2)


@contextlib.contextmanager
def _database(path):
    db = sqlite3.connect(path, timeout=5, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=FULL")
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


class ResearchLedger:
    edition = "top40-v10"
    path_guard = staticmethod(private_root)
    engine_policy = ENGINE_POLICY

    @staticmethod
    def owned_artifact(entry, *, synthetic=False):
        from .release import artifact

        return artifact(entry, synthetic=synthetic)

    def __init__(
        self, root, *, limits, binding, synthetic=False, now=time.time, organizer_canary=False
    ):
        if type(organizer_canary) is not bool or organizer_canary and not synthetic:
            raise ValueError("organizer canaries require isolated synthetic qualification roots")
        self.teams = ("canary-01",) if organizer_canary else self.engine_policy.teams
        self.root = self.path_guard(root, synthetic=synthetic)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.path_guard(self.root / "research.sqlite", synthetic=synthetic)
        self.clock_path = self.path_guard(self.root / "clock.sqlite", synthetic=synthetic)
        for path in (self.path, self.clock_path):
            if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
                raise ValueError("V10 ledger aliases are forbidden")
        self.limits, self.now, self.synthetic = limits, now, synthetic
        identity = canonical(
            dict(
                schema=f"{self.edition}-budget-v1",
                limits=dataclasses.asdict(limits),
                binding=binding,
                synthetic=synthetic,
                teams=self.teams,
            )
        ).decode()
        self._clock_binding = identity
        new_clock = not self.clock_path.exists()
        with self.transaction() as db:
            existing = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if existing and not any(row[0] == "metadata" for row in existing):
                raise ValueError("an inherited ledger cannot be imported into V10")
            if not existing and not new_clock:
                raise ValueError("V10 resource ledger is missing; explicit repair required")
            if existing:
                old = db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()
                if old is None or old[0] != identity:
                    raise ValueError("V10 ledger source/policy/plan/runtime binding changed")
                if new_clock:
                    raise ValueError("V10 clock checkpoint is missing; explicit repair required")
            with _database(self.clock_path) as clock:
                if new_clock:
                    clock.execute(
                        "CREATE TABLE observation("
                        "id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT NOT NULL, "
                        "high_water REAL NOT NULL CHECK(high_water>=0))"
                    )
                    clock.execute("INSERT INTO observation VALUES(1,?,0)", (identity,))
                saved = clock.execute("SELECT binding FROM observation WHERE id=1").fetchone()
                if saved is None or saved[0] != identity:
                    raise ValueError("V10 clock checkpoint binding changed")
            # executescript would commit schema changes before their binding was validated.
            schema = """
                CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS rounds(
                    team TEXT NOT NULL, number INTEGER NOT NULL, seconds REAL NOT NULL DEFAULT 0,
                    running REAL, main TEXT, closed INTEGER NOT NULL DEFAULT 0, last_time REAL,
                    PRIMARY KEY(team,number));
                CREATE TABLE IF NOT EXISTS requests(
                    id TEXT PRIMARY KEY, team TEXT NOT NULL, round INTEGER NOT NULL,
                    reserved INTEGER NOT NULL, used INTEGER, status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tickets(
                    team TEXT NOT NULL, round INTEGER NOT NULL, identity TEXT NOT NULL,
                    kind TEXT NOT NULL, status TEXT NOT NULL, result_sha256 TEXT,
                    PRIMARY KEY(team,round,identity));
                CREATE TABLE IF NOT EXISTS credits(
                    id TEXT PRIMARY KEY, team TEXT NOT NULL, round INTEGER NOT NULL,
                    seconds REAL NOT NULL, reason TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS usage_quarantines(
                    request_id TEXT PRIMARY KEY, proof TEXT NOT NULL, sha256 TEXT NOT NULL);
            """
            for statement in schema.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute("INSERT OR IGNORE INTO metadata VALUES('binding',?)", (identity,))
        self.path.chmod(0o600)
        self.clock_path.chmod(0o600)

    def transaction(self):
        return _database(self.path)

    def _stamp(self, value=None):
        now = self.now()
        if type(now) not in (int, float) or not math.isfinite(now) or now < 0:
            raise ValueError("invalid host clock")
        if (
            not self.clock_path.is_file()
            or self.clock_path.is_symlink()
            or self.clock_path.stat().st_nlink != 1
        ):
            raise ValueError("V10 clock checkpoint is missing or aliased")
        # A refused/rolled-back budget transaction must still retain its observed host time.
        with _database(self.clock_path) as clock:
            saved = clock.execute("SELECT * FROM observation WHERE id=1").fetchone()
            if saved is None or saved["binding"] != self._clock_binding:
                raise ValueError("V10 clock checkpoint binding changed")
            peak = saved["high_water"]
            if type(peak) not in (int, float) or not math.isfinite(peak) or peak < 0:
                raise ValueError("invalid V10 clock checkpoint")
            if now < peak:
                raise BudgetExceeded("host clock moved backwards")
            if now > peak:
                clock.execute("UPDATE observation SET high_water=? WHERE id=1", (now,))
        value = now if value is None else value
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= now:
            raise ValueError("invalid host clock")
        return value

    def _row(self, db, team, number):
        if team not in self.teams or type(number) is not int:
            raise ValueError("explicit V10 team and round required")
        row = db.execute(
            "SELECT * FROM rounds WHERE team=? AND number=?", (team, number)
        ).fetchone()
        if row is None:
            raise ValueError("research round was not admitted")
        return row

    def _seconds(self, db, team):
        now = self._stamp()
        rows = db.execute("SELECT seconds,running FROM rounds WHERE team=?", (team,)).fetchall()
        if any(row["running"] is not None and row["running"] > now for row in rows):
            raise BudgetExceeded("host clock moved backwards")
        elapsed = sum(
            row["seconds"] + (now - row["running"] if row["running"] is not None else 0)
            for row in rows
        )
        credited = db.execute(
            "SELECT coalesce(sum(seconds),0) FROM credits WHERE team=?", (team,)
        ).fetchone()[0]
        return max(0, elapsed - credited)

    def _round_seconds(self, db, row):
        credit = db.execute(
            "SELECT coalesce(sum(seconds),0) FROM credits WHERE team=? AND round=?",
            (row["team"], row["number"]),
        ).fetchone()[0]
        return max(
            0,
            row["seconds"]
            - credit
            + (self._stamp() - row["running"] if row["running"] is not None else 0),
        )

    def _quarantined(self, db, team):
        held = set()
        for saved in db.execute(
            "SELECT q.* FROM usage_quarantines q JOIN requests r ON r.id=q.request_id "
            "WHERE r.team=? AND r.status!='settled'",
            (team,),
        ):
            proof = json.loads(saved["proof"])
            request = dict(
                db.execute("SELECT * FROM requests WHERE id=?", (saved["request_id"],)).fetchone()
            )
            if (
                hashlib.sha256(saved["proof"].encode()).hexdigest() != saved["sha256"]
                or request != proof["request"] | {"status": "unknown"}
                or request["team"] != team
                or request["used"] is not None
            ):
                raise BudgetExceeded("quarantined usage binding changed")
            held.add(request["id"])
        return held

    def _resources(self, db, team, *, active_only=False):
        rows = db.execute("SELECT * FROM requests WHERE team=?", (team,)).fetchall()
        if active_only:
            quarantined = self._quarantined(db, team)
            rows = [row for row in rows if row["id"] not in quarantined]
        used = sum(row["used"] or 0 for row in rows)
        held = sum(row["reserved"] for row in rows if row["status"] != "settled")
        unknown = any(row["status"] == "unknown" for row in rows)
        return used, held, unknown

    def _overrun(self, db, team):
        return (
            db.execute("SELECT 1 FROM requests WHERE team=? AND used>reserved", (team,)).fetchone()
            is not None
        )

    def _research(self, db, row):
        used, _, unknown = self._resources(db, row["team"], active_only=True)
        if (
            unknown
            or self.limits.tokens is not None
            and used > self.limits.tokens
            or self._overrun(db, row["team"])
        ):
            raise BudgetExceeded("unknown usage or actual inference overrun blocks research")
        if (
            row["closed"]
            or row["main"] is not None
            or row["running"] is None
            or self._seconds(db, row["team"]) >= self.limits.active_seconds
            or self._round_seconds(db, row) >= self.limits.round_seconds
        ):
            raise BudgetExceeded("research is closed, stopped or exhausted")
        if db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone():
            raise BudgetExceeded("all research is frozen before outer validation")

    def prepare_round(self, team, number):
        """Admit a stopped round without inventing process admission or elapsed research."""
        if (
            team not in self.teams
            or type(number) is not int
            or not 1 <= number <= self.limits.rounds
        ):
            raise ValueError("team or round outside the frozen research mandate")
        with self.transaction() as db:
            self._stamp()
            if db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone():
                raise BudgetExceeded("research is frozen")
            rows = db.execute(
                "SELECT * FROM rounds WHERE team=? ORDER BY number", (team,)
            ).fetchall()
            if any(row["number"] == number for row in rows):
                return
            if number != len(rows) + 1 or any(not row["closed"] for row in rows):
                raise BudgetExceeded("earlier rounds must remain present and closed")
            used, held, unknown = self._resources(db, team)
            unknown = self._resources(db, team, active_only=True)[2]
            if (
                unknown
                or self.limits.tokens is not None
                and used + held > self.limits.tokens
                or self._overrun(db, team)
            ):
                raise BudgetExceeded("edition budget exhausted or unknown usage held")
            db.execute("INSERT INTO rounds(team,number) VALUES(?,?)", (team, number))

    def start(self, team, number, *, started_at=None):
        if (
            team not in self.teams
            or type(number) is not int
            or not 1 <= number <= self.limits.rounds
        ):
            raise ValueError("team or round outside the frozen research mandate")
        with self.transaction() as db:
            stamp = self._stamp(started_at)
            if db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone():
                raise BudgetExceeded("research is frozen")
            used, held, unknown = self._resources(db, team)
            unknown = self._resources(db, team, active_only=True)[2]
            if (
                self._seconds(db, team) >= self.limits.active_seconds
                or unknown
                or self.limits.tokens is not None
                and used + held > self.limits.tokens
                or self._overrun(db, team)
            ):
                raise BudgetExceeded("edition budget exhausted or unknown usage held")
            previous = db.execute(
                "SELECT * FROM rounds WHERE team=? ORDER BY number", (team,)
            ).fetchall()
            if any(row["last_time"] is not None and row["last_time"] > stamp for row in previous):
                raise BudgetExceeded("host clock moved backwards")
            row = next((row for row in previous if row["number"] == number), None)
            if row is None:
                if number != len(previous) + 1 or any(not row["closed"] for row in previous):
                    raise BudgetExceeded("earlier rounds must remain present and closed")
                db.execute("INSERT INTO rounds(team,number) VALUES(?,?)", (team, number))
            elif row["closed"] or row["main"] is not None:
                raise BudgetExceeded("a frozen round cannot restart")
            elif self._round_seconds(db, row) >= self.limits.round_seconds:
                raise BudgetExceeded("the research round's active hour is exhausted")
            elif row["running"] is not None:
                if started_at is not None and row["running"] != stamp:
                    raise ValueError("a running segment cannot change its start timestamp")
                return
            if db.execute("SELECT 1 FROM rounds WHERE running IS NOT NULL").fetchone():
                raise BudgetExceeded("the single CPU research slot is occupied")
            if db.execute("SELECT 1 FROM tickets WHERE status='begun'").fetchone():
                raise BudgetExceeded("an evaluation is running or awaits reconciliation")
            db.execute(
                "UPDATE rounds SET running=? WHERE team=? AND number=?",
                (stamp, team, number),
            )

    def _stop(self, db, row, *, ended_at=None):
        stamp = self._stamp(ended_at)
        if row["last_time"] is not None and stamp < row["last_time"]:
            raise BudgetExceeded("host clock moved backwards")
        if row["running"] is not None:
            elapsed = stamp - row["running"]
            if elapsed < 0:
                raise BudgetExceeded("host clock moved backwards")
            db.execute(
                "UPDATE rounds SET seconds=seconds+?,running=NULL,last_time=? "
                "WHERE team=? AND number=?",
                (elapsed, stamp, row["team"], row["number"]),
            )
        elif ended_at is not None:
            db.execute(
                "UPDATE rounds SET last_time=? WHERE team=? AND number=?",
                (stamp, row["team"], row["number"]),
            )

    def stop(self, team, number, *, ended_at=None):
        with self.transaction() as db:
            self._stop(db, self._row(db, team, number), ended_at=ended_at)

    def credit_incident(self, team, number, incident, seconds, reason):
        if (
            not isinstance(incident, str)
            or not 0 < len(incident) <= 256
            or type(seconds) not in (int, float)
            or not math.isfinite(seconds)
            or not 0 < seconds <= self.limits.active_seconds
            or not isinstance(reason, str)
            or not 0 < len(reason) <= 8192
        ):
            raise ValueError("bounded host incident identity, duration and reason required")
        with self.transaction() as db:
            row = self._row(db, team, number)
            old = db.execute("SELECT * FROM credits WHERE id=?", (incident,)).fetchone()
            if old:
                if (old["team"], old["round"], old["seconds"], old["reason"]) != (
                    team,
                    number,
                    seconds,
                    reason,
                ):
                    raise ValueError("incident identity reused")
                return
            if (
                row["closed"]
                or db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone()
            ):
                raise BudgetExceeded("closed research credits cannot be amended")
            elapsed = row["seconds"] + (
                self._stamp() - row["running"] if row["running"] is not None else 0
            )
            prior = db.execute(
                "SELECT coalesce(sum(seconds),0) FROM credits WHERE team=? AND round=?",
                (team, number),
            ).fetchone()[0]
            remaining = elapsed - prior
            if remaining <= 0:
                return  # No uncredited time to record
            if seconds > remaining:
                raise ValueError("credit cannot cover idle or previously credited time")
            db.execute(
                "INSERT INTO credits VALUES(?,?,?,?,?)", (incident, team, number, seconds, reason)
            )

    def reserve_inference(self, team, number, request_id, *, input_bound, maximum_output):
        if (
            not isinstance(request_id, str)
            or not 1 <= len(request_id) <= 128
            or any(type(v) is not int or v < 0 for v in (input_bound, maximum_output))
            or maximum_output == 0
        ):
            raise ValueError("bounded request identity and aggregate token reservation required")
        with self.transaction() as db:
            self._research(db, self._row(db, team, number))
            used, held, unknown = self._resources(db, team)
            if self._resources(db, team, active_only=True)[2] or (
                self.limits.tokens is not None
                and used + held + input_bound + maximum_output > self.limits.tokens
            ):
                raise BudgetExceeded("cumulative inference ceiling or unknown usage hold")
            if db.execute("SELECT 1 FROM requests WHERE id=?", (request_id,)).fetchone():
                raise BudgetExceeded("an admitted request cannot be issued twice")
            db.execute(
                "INSERT INTO requests VALUES(?,?,?,?,NULL,'pending')",
                (request_id, team, number, input_bound + maximum_output),
            )

    def mark_unknown(self, request_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None or row["status"] == "settled":
                raise ValueError("only an unresolved request can be held")
            db.execute("UPDATE requests SET status='unknown' WHERE id=?", (request_id,))
        self.stop(row["team"], row["round"])

    def quarantine_inference(self, request_id, *, evidence):
        """Retain the full unknown charge after the host proves its old actor is closed."""
        artifact = self.owned_artifact

        path = artifact(evidence, synthetic=self.synthetic)
        proof = json.loads(path.read_bytes())
        original = proof.get("request", {})
        if (
            proof.get("schema") != f"{self.edition}-closed-inference-v1"
            or proof.get("owned_processes_reaped") is not True
            or original.get("id") != request_id
            or original.get("used") is not None
            or original.get("status") not in ("pending", "unknown")
            or original.get("team") not in self.teams
            or type(original.get("round")) is not int
        ):
            raise ValueError("exact host closure evidence is required")
        records = [
            json.loads(line)
            for line in artifact(proof["provider_records"], synthetic=self.synthetic)
            .read_text()
            .splitlines()
        ]
        own = [r for r in records if r.get("id") == request_id]
        if any(
            r.get("usage") or r.get("usage_known") or r.get("event") == "completed" for r in own
        ):
            raise BudgetExceeded("original usage must be reconciled when known")
        stopped_at = None
        if "host_stop" in proof:
            from .recovery import require_closed

            stop = json.loads(artifact(proof["host_stop"], synthetic=self.synthetic).read_bytes())
            segment = stop.get("closed_segment", {})
            stopped_at = stop.get("ended_at")
            if (
                "native_receipt" in proof
                or stop.get("schema") != f"{self.edition}-observed-host-stop-v1"
                or stop.get("owned_processes_reaped") is not True
                or stop.get("team") != original["team"]
                or stop.get("round") != original["round"]
                or not isinstance(stop.get("unit"), str)
                or not stop["unit"].startswith(self.edition + "-")
                or type(stopped_at) not in (int, float)
                or not math.isfinite(stopped_at)
                or segment.get("ended") != stopped_at
                or Path(proof["provider_records"]["path"]).name
                != str(segment.get("segment_id")) + ".inference.jsonl"
            ):
                raise ValueError("exact host stop and original inference segment required")
            journal = [
                json.loads(line)
                for line in artifact(stop["ended_at_source"], synthetic=self.synthetic)
                .read_text()
                .splitlines()
            ]
            before = json.loads(
                artifact(stop["original_state"], synthetic=self.synthetic).read_bytes()
            )
            requests = [r for r in own if r.get("event") == "request"]
            if (
                before.get("team") != original["team"]
                or len(requests) != 1
                or requests[0].get("scope", {}).get("thread_id")
                not in before.get("sessions", {}).values()
                or type(requests[0].get("at")) not in (int, float)
                or not math.isfinite(requests[0]["at"])
                or requests[0]["at"] > stopped_at
                or not any(
                    row.get("USER_UNIT") == stop.get("unit", "") + ".service"
                    and row.get("MESSAGE", "").startswith("Stopped ")
                    and row.get("__REALTIME_TIMESTAMP") == str(round(stopped_at * 1_000_000))
                    for row in journal
                )
            ):
                raise BudgetExceeded("original actor and systemd stop evidence required")
            stages = json.loads(artifact(stop["stage_map"], synthetic=self.synthetic).read_bytes())
            if stages.get("round") != original["round"] or stages.get("release") != stop.get(
                "release"
            ):
                raise BudgetExceeded("host stop crosses the original release or round")
            require_closed(
                self.path_guard(
                    stages["stages"][original["team"]]["stage"], synthetic=self.synthetic
                )
            )
        else:
            native = json.loads(
                artifact(proof["native_receipt"], synthetic=self.synthetic).read_bytes()
            )
            if (
                type(native.get("exit_code")) is not int
                or native.get("init_ok") is not True
                or not any(
                    r.get("event") == "provider_error" and not r.get("usage_known") for r in own
                )
            ):
                raise BudgetExceeded("original usage must be reconciled when known")
        with self.transaction() as db:
            admitted = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if admitted is None or dict(admitted) not in (
                original,
                original | {"status": "unknown"},
            ):
                raise BudgetExceeded("original inference reservation changed")
            stopped = self._row(db, admitted["team"], admitted["round"])
            if stopped["running"] is not None or stopped["closed"] or stopped["main"] is not None:
                raise BudgetExceeded("only a stopped unfinished actor can be quarantined")
            if stopped_at is not None and stopped["last_time"] != stopped_at:
                raise BudgetExceeded("host stop must match the original charged end time")
        self.mark_unknown(request_id)
        body = canonical(proof).decode()
        with self.transaction() as db:
            actual = dict(db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone())
            row = self._row(db, actual["team"], actual["round"])
            if (
                actual != original | {"status": "unknown"}
                or row["running"] is not None
                or row["closed"]
                or self._overrun(db, actual["team"])
            ):
                raise BudgetExceeded("closed inference or research identity changed")
            old = db.execute(
                "SELECT proof FROM usage_quarantines WHERE request_id=?", (request_id,)
            ).fetchone()
            if old is not None and old[0] != body:
                raise ValueError("quarantine evidence cannot be rewritten")
            db.execute(
                "INSERT OR IGNORE INTO usage_quarantines VALUES(?,?,?)",
                (request_id, body, hashlib.sha256(body.encode()).hexdigest()),
            )

    def settle_inference(self, request_id, *, input_tokens, output_tokens):
        if any(type(v) is not int or v < 0 for v in (input_tokens, output_tokens)):
            raise ValueError("actual provider usage, including cached input, is required")
        used = input_tokens + output_tokens
        with self.transaction() as db:
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None or row["status"] == "settled" and row["used"] != used:
                raise ValueError("missing admission or conflicting actual usage")
            # Record actual overruns; refusing settlement would erase known usage.
            db.execute("UPDATE requests SET used=?,status='settled' WHERE id=?", (used, request_id))
        # Actual usage must survive a separate host-clock failure during parking.
        if used > row["reserved"]:
            with self.transaction() as db:
                current = db.execute(
                    "SELECT number FROM rounds WHERE team=? AND running IS NOT NULL", (row["team"],)
                ).fetchone()
            self.stop(row["team"], current[0] if current else row["round"])

    def _selection(self, db, team, number):
        row = db.execute(
            "SELECT value FROM metadata WHERE key=?", (f"selection:{team}:{number}",)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def selection_info(self, team, number):
        with self.transaction() as db:
            self._row(db, team, number)
            return self._selection(db, team, number)

    def selection_version(self, team, number):
        with self.transaction() as db:
            row = self._row(db, team, number)
            info = self._selection(db, team, number)
            return int(
                info is not None and row["main"] not in (None, info["previous_round"]["main"])
            )

    def _selection_main(self, db, release, team, number, identity):
        from types import SimpleNamespace

        from .inner import _change
        from .release import artifact
        from .service import OrganizerService

        sha256(identity)
        ticket = db.execute(
            "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
            (team, number, identity),
        ).fetchone()
        if (
            ticket is None
            or ticket["kind"] not in ("main", "baseline")
            or ticket["status"] not in ("complete", "cached")
        ):
            raise BudgetExceeded("selection can use only this team's completed round2 mains")
        result = json.loads(
            artifact(
                dict(
                    path=str(self.root / "inner/results" / (identity + ".json")),
                    sha256=ticket["result_sha256"],
                ),
                synthetic=self.synthetic,
            ).read_bytes()
        )
        if (
            result.get("identity") != identity
            or result.get("team") != team
            or result.get("release") != release.identity
            or result.get("status") != "development_pass"
        ):
            raise BudgetExceeded("a development-passing immutable own main is required")
        for entry in result.get("artifacts", []):
            artifact(entry, synthetic=self.synthetic)
        if (
            OrganizerService._identity(
                SimpleNamespace(release=release),
                team,
                result["source_sha256"],
                result["configuration"],
            )
            != identity
        ):
            raise ValueError("selection main differs from its source/configuration binding")
        registered = db.execute(
            "SELECT specification FROM registrations WHERE team=? AND round=?", (team, number)
        ).fetchone()
        if registered is None:
            raise BudgetExceeded("selection requires the original diagnostic registration")
        specification = json.loads(registered[0])
        configurations = [
            _change(result["configuration"], rule)
            for rule in specification["robustness"] + specification["ablations"]
        ]
        if len({digest(value) for value in [result["configuration"], *configurations]}) != 7:
            raise BudgetExceeded("selection controls must remain material and distinct")
        identities = [
            OrganizerService._identity(
                SimpleNamespace(release=release), team, result["source_sha256"], value
            )
            for value in configurations
        ]
        missing = 0
        for chosen in identities:
            old = db.execute(
                "SELECT status,result_sha256 FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, chosen),
            ).fetchone()
            if old is None:
                missing += 1
            elif old["status"] not in ("complete", "cached"):
                raise BudgetExceeded("a failed or unfinished diagnostic requires reconciliation")
            else:
                artifact(
                    dict(
                        path=str(self.root / "inner/results" / (chosen + ".json")),
                        sha256=old["result_sha256"],
                    ),
                    synthetic=self.synthetic,
                )
        return result, missing

    def open_selection_checkpoint(self, team, number, *, evidence):
        """Host-only, one cached-main choice; original time, tickets and sources stay fixed."""
        from .recovery import require_closed
        from .release import artifact, load_release

        proof = json.loads(artifact(evidence, synthetic=self.synthetic).read_bytes())
        if (
            number != 2
            or self.limits.rounds != 2
            or proof.get("schema") != "top40-v10-cached-selection-v1"
            or proof.get("team") != team
            or proof.get("round") != number
            or proof.get("limits") != dataclasses.asdict(self.limits)
        ):
            raise ValueError("exact original round2 selection grant required")
        decision = json.loads(artifact(proof["decision"], synthetic=self.synthetic).read_bytes())
        request = json.loads(
            artifact(decision["authorization"], synthetic=self.synthetic).read_bytes()
        )
        if (
            decision.get("action") != "one_cached_round2_selection_with_remaining_resources"
            or request.get("user_launch_authorized") is not True
            or not request.get("user_words")
        ):
            raise ValueError("recorded host selection decision and launch authorization required")
        previous = json.loads(
            artifact(proof["previous_state"], synthetic=self.synthetic).read_bytes()
        )
        checks = json.loads(
            artifact(proof["previous_checks"], synthetic=self.synthetic).read_bytes()
        )
        if (
            previous.get("team") != team
            or previous.get("checks") != checks
            or checks.get("eligible_for_outer") is not False
            or checks.get("result_identity")
            != digest({k: v for k, v in checks.items() if k != "result_identity"})
            or checks.get("binding", {}).get("main") != proof["previous_round"]["main"]
        ):
            raise ValueError("only an unchanged failed checkpoint can receive selection review")
        release = load_release(artifact(proof["release"], synthetic=self.synthetic))
        if (
            release.root != self.root
            or release.limits != self.limits
            or release.identity != json.loads(self._clock_binding)["binding"]["release"]
        ):
            raise ValueError("selection release differs from this exact ledger")
        stage = private_root(proof["stage"], synthetic=self.synthetic)
        stage_map = json.loads(artifact(proof["stage_map"], synthetic=self.synthetic).read_bytes())
        if (
            stage_map.get("release") != release.identity
            or stage_map.get("round") != number
            or stage_map["stages"][team]["stage"] != str(stage)
        ):
            raise ValueError("selection stage differs from the original team/round")
        require_closed(stage)
        allowed = proof.get("allowed_mains")
        if (
            not isinstance(allowed, list)
            or not allowed
            or len(allowed) != len(set(allowed))
            or proof["previous_round"]["main"] in allowed
        ):
            raise ValueError("a nonempty unique own-main whitelist is required")
        with self.transaction() as db:
            prior = self._selection(db, team, number)
            if prior is not None:
                if prior != proof:
                    raise ValueError("selection grant is immutable")
                return prior
            row = self._row(db, team, number)
            if (
                dict(row) != proof["previous_round"]
                or not row["closed"]
                or row["main"] is None
                or self._round_seconds(db, row) >= self.limits.round_seconds
                or db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone()
                or db.execute("SELECT 1 FROM rounds WHERE running IS NOT NULL").fetchone()
                or db.execute("SELECT 1 FROM tickets WHERE status='begun'").fetchone()
                or (self.root / "outer-batch.json").exists()
                or self._resources(db, team, active_only=True)[1]
            ):
                raise BudgetExceeded(
                    "selection requires an idle unfinished budget before future freeze"
                )
            history = db.execute("SELECT * FROM rounds").fetchall()
            if len(history) != len(self.teams) * self.limits.rounds or any(
                not r["closed"] and self._selection(db, r["team"], r["number"]) is None
                for r in history
            ):
                raise BudgetExceeded("the complete original research field must finish first")
            count = db.execute("SELECT count(*) FROM tickets WHERE team=?", (team,)).fetchone()[0]
            for identity in allowed:
                _, missing = self._selection_main(db, release, team, number, identity)
                if count + missing > self.limits.configurations:
                    raise BudgetExceeded(
                        "reserve the complete diagnostic set within the original ticket total"
                    )
            cutoff = db.execute("SELECT coalesce(max(rowid),0) FROM tickets").fetchone()[0]
            if cutoff != proof.get("ticket_cutoff"):
                raise BudgetExceeded("ticket history changed before selection grant")
            db.execute(
                "INSERT INTO metadata VALUES(?,?)",
                (f"selection:{team}:{number}", canonical(proof).decode()),
            )
            db.execute(
                "UPDATE rounds SET main=NULL,closed=0 WHERE team=? AND number=?", (team, number)
            )
            return proof

    def begin_configuration(self, team, number, identity, kind):
        sha256(identity)
        if kind not in CATEGORIES:
            raise ValueError("unknown configuration category")
        with self.transaction() as db:
            row = self._row(db, team, number)
            if (
                row["closed"]
                or db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone()
            ):
                raise BudgetExceeded("research and diagnostics are frozen")
            if kind in ("baseline", "main"):
                self._research(db, row)
            elif row["main"] is None:
                raise BudgetExceeded("automatic diagnostics require an immutable main")
            selection = self._selection(db, team, number)
            if (
                selection is not None
                and kind in ("main", "baseline")
                and identity not in selection["allowed_mains"]
            ):
                raise BudgetExceeded(
                    "selection review admits only its already completed main whitelist"
                )
            old = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if selection is not None and kind in ("main", "baseline") and old is None:
                raise BudgetExceeded(
                    "new source/configuration trials are closed during selection review"
                )
            if old is not None:
                if old["status"] not in ("complete", "cached"):
                    raise BudgetExceeded("unfinished or failed evaluation needs explicit recovery")
                return dict(old)
            total = db.execute("SELECT count(*) FROM tickets WHERE team=?", (team,)).fetchone()[0]
            cutoff = (
                selection["ticket_cutoff"]
                if selection is not None and kind in ("robustness", "ablation")
                else 0
            )
            category = db.execute(
                "SELECT count(*) FROM tickets WHERE team=? AND round=? AND kind=? AND rowid>?",
                (team, number, kind, cutoff),
            ).fetchone()[0]
            if total >= self.limits.configurations or category >= CATEGORIES[kind]:
                raise BudgetExceeded("edition or round configuration ceiling exhausted")
            if db.execute(
                "SELECT 1 FROM rounds WHERE running IS NOT NULL AND (team!=? OR number!=?)",
                (team, number),
            ).fetchone():
                raise BudgetExceeded("the single CPU slot is occupied by another research round")
            if db.execute("SELECT 1 FROM tickets WHERE status='begun'").fetchone():
                raise BudgetExceeded("an evaluation is already running or awaits reconciliation")
            prior = db.execute(
                "SELECT result_sha256 FROM tickets WHERE team=? AND identity=? "
                "AND status IN ('complete','cached')",
                (team, identity),
            ).fetchone()
            status, result = ("cached", prior[0]) if prior else ("begun", None)
            db.execute(
                "INSERT INTO tickets VALUES(?,?,?,?,?,?)",
                (team, number, identity, kind, status, result),
            )
            return dict(identity=identity, kind=kind, status=status, result_sha256=result)

    def finish_configuration(self, team, number, identity, *, status, result_sha256=None):
        if status not in ("complete", "failed", "rejected"):
            raise ValueError("a terminal evaluation status is required")
        if status == "complete":
            sha256(result_sha256)
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if (
                row is not None
                and row["status"] == status
                and row["result_sha256"] == result_sha256
            ):
                return
            if row is None or row["status"] != "begun":
                raise ValueError("only an admitted unfinished evaluation can complete")
            db.execute(
                "UPDATE tickets SET status=?,result_sha256=? "
                "WHERE team=? AND round=? AND identity=?",
                (status, result_sha256, team, number, identity),
            )

    def freeze_main(self, team, number, identity):
        with self.transaction() as db:
            row = self._row(db, team, number)
            chosen = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if (
                row["closed"]
                or row["main"] not in (None, identity)
                or chosen is None
                or chosen["kind"] not in ("baseline", "main")
                or chosen["status"] not in ("complete", "cached")
            ):
                raise BudgetExceeded("main freeze requires one immutable completed candidate")
            selection = self._selection(db, team, number)
            if selection is not None and identity not in [
                *selection["allowed_mains"],
                selection["previous_round"]["main"],
            ]:
                raise BudgetExceeded("selection freeze is outside its immutable own-main grant")
            used, held, _ = self._resources(db, team, active_only=True)
            if (
                held
                or self.limits.tokens is not None
                and used > self.limits.tokens
                or self._overrun(db, team)
            ):
                raise BudgetExceeded("inference must close before source freeze")
            self._stop(db, row)
            db.execute(
                "UPDATE rounds SET main=? WHERE team=? AND number=?", (identity, team, number)
            )

    def close_round(self, team, number):
        with self.transaction() as db:
            row = self._row(db, team, number)
            if (
                self._resources(db, team, active_only=True)[1]
                or db.execute(
                    "SELECT 1 FROM tickets WHERE team=? AND round=? AND status='begun'",
                    (team, number),
                ).fetchone()
            ):
                raise BudgetExceeded("usage and evaluations must close before the round")
            self._stop(db, row)
            db.execute("UPDATE rounds SET closed=1 WHERE team=? AND number=?", (team, number))

    def freeze_research(self):
        with self.transaction() as db:
            rows = db.execute("SELECT * FROM rounds").fetchall()
            if len(rows) != len(self.teams) * self.limits.rounds or any(
                not r["closed"] for r in rows
            ):
                raise BudgetExceeded(
                    "every team's complete round history must close before outer data"
                )
            db.execute("INSERT OR IGNORE INTO metadata VALUES('research_closed','1')")

    def frozen_candidates(self):
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone():
                raise BudgetExceeded("all research must freeze before outer candidate access")
            return [
                dict(row)
                for row in db.execute(
                    "SELECT r.team,r.number AS round,r.main AS identity,t.result_sha256 "
                    "FROM rounds r JOIN tickets t ON r.team=t.team AND r.number=t.round "
                    "AND r.main=t.identity ORDER BY r.team,r.number"
                )
            ]

    def frozen_main(self, team, number):
        with self.transaction() as db:
            row = self._row(db, team, number)
            if row["main"] is None:
                return None
            result = db.execute(
                "SELECT identity,result_sha256 FROM tickets "
                "WHERE team=? AND round=? AND identity=? AND status IN ('complete','cached')",
                (team, number, row["main"]),
            ).fetchone()
            if result is None:
                raise ValueError("main freeze has no completed ticket")
            return dict(result)

    def snapshot(self, team):
        with self.transaction() as db:
            rounds = []
            for row in db.execute("SELECT * FROM rounds WHERE team=? ORDER BY number", (team,)):
                credit = db.execute(
                    "SELECT coalesce(sum(seconds),0) FROM credits WHERE team=? AND round=?",
                    (team, row["number"]),
                ).fetchone()[0]
                requests = db.execute(
                    "SELECT * FROM requests WHERE team=? AND round=?", (team, row["number"])
                ).fetchall()
                rounds.append(
                    dict(
                        round=row["number"],
                        team=team,
                        active_seconds=row["seconds"]
                        + (self._stamp() - row["running"] if row["running"] is not None else 0)
                        - credit,
                        tokens_used=sum(r["used"] or 0 for r in requests),
                        tokens_reserved=sum(
                            r["reserved"] for r in requests if r["status"] != "settled"
                        ),
                        tickets=[
                            dict(t)
                            for t in db.execute(
                                "SELECT identity,kind,status,result_sha256 FROM tickets "
                                "WHERE team=? AND round=? ORDER BY rowid",
                                (team, row["number"]),
                            )
                        ],
                    )
                )
            return summarize_search(rounds, expected_rounds=self.limits.rounds)
