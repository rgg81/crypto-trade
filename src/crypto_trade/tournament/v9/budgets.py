"""Durable organizer ledger for shared research, inference and configuration ceilings."""

from __future__ import annotations

import contextlib
import dataclasses
import math
import re
import sqlite3
import time
import uuid
from pathlib import Path

from .artifacts import canonical
from .policy import POLICY


class BudgetExceeded(RuntimeError):  # noqa: N818 - public resource-refusal type
    """The host refused work before resources or market feedback were released."""


class InferenceAdmissionRefused(BudgetExceeded):  # noqa: N818
    """A known local refusal; its bounded diagnostics stay in organizer records."""

    def __init__(self, reason, *, remaining_tokens):
        super().__init__("shared inference admission refused")
        self.reason = reason
        self.remaining_tokens = remaining_tokens


class InferenceContextPressure(InferenceAdmissionRefused):  # noqa: N818
    """One durable, host-scoped maintenance opportunity, never an inference reservation."""


class InferenceRoleClosed(BudgetExceeded):  # noqa: N818
    """A durable handoff closed this host-bound actor's inference authority."""


@dataclasses.dataclass(frozen=True)
class InferenceContext:
    team: str
    role: str
    handoff_seq: int

    def __post_init__(self):
        # Ledger membership remains authoritative; canaries are isolated host rehearsals.
        if (
            type(self.team) is not str
            or (
                self.team not in POLICY.teams
                and re.fullmatch(r"canary-[0-9]{2}", self.team) is None
                # POLICY.teams is the eight-team default of the original engine. An edition may
                # run a wider roster (V14 runs ten), and refusing its ninth team here turned two
                # teams away at launch for the whole tournament. Ledger membership is checked
                # before this context is built, so the shape of the name is the right guard.
                and re.fullmatch(r"team-[0-9]{2}", self.team) is None
            )
            or type(self.role) is not str
            or self.role not in ("researcher", "engineer")
            or type(self.handoff_seq) is not int
            or self.handoff_seq < 0
        ):
            raise ValueError("invalid host inference context")


@dataclasses.dataclass(frozen=True)
class HostResourceEpoch:
    """Only the fixed reviewed host runner may supply an independently pinned approval.

    The runner MUST first verify old service/cgroup death and every referenced original
    artifact. This type is not itself evidence of those external checks.
    """

    authorization_json: str
    independently_approved_sha256: str


class ResearchLedger:
    def __init__(self, path: Path, *, now=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.now = now
        self._resource_epoch_holds = {}  # empty/default authority always parks unknown usage
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS teams (
                    team TEXT PRIMARY KEY, seconds REAL NOT NULL DEFAULT 0,
                    running REAL, tokens INTEGER NOT NULL DEFAULT 0,
                    credit REAL NOT NULL DEFAULT 0, main TEXT, prereg TEXT,
                    frozen INTEGER NOT NULL DEFAULT 0, last_stopped REAL);
                CREATE TABLE IF NOT EXISTS requests (
                    id TEXT PRIMARY KEY, team TEXT NOT NULL, reserved INTEGER NOT NULL,
                    usage INTEGER, status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS context_maintenance (
                    team TEXT NOT NULL, role TEXT NOT NULL, handoff_seq INTEGER NOT NULL,
                    thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                    refused_request_id TEXT NOT NULL UNIQUE, input_bound INTEGER NOT NULL,
                    remaining_tokens INTEGER NOT NULL,
                    PRIMARY KEY(team,role,handoff_seq,thread_id));
                CREATE TABLE IF NOT EXISTS configurations (
                    team TEXT NOT NULL, identity TEXT NOT NULL, kind TEXT NOT NULL,
                    status TEXT NOT NULL, result TEXT,
                    PRIMARY KEY(team,identity));
                CREATE TABLE IF NOT EXISTS handoffs (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, team TEXT NOT NULL,
                    role TEXT NOT NULL, message TEXT NOT NULL, consumed INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS approvals (
                    team TEXT PRIMARY KEY, specification TEXT NOT NULL, review TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS service_usage (
                    team TEXT PRIMARY KEY, requests INTEGER NOT NULL, bytes INTEGER NOT NULL,
                    tokens REAL NOT NULL, last REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS incidents (
                    id TEXT PRIMARY KEY, team TEXT NOT NULL, reason TEXT NOT NULL,
                    credited_seconds REAL NOT NULL);
            """)
            if "last_stopped" not in {
                row["name"] for row in db.execute("PRAGMA table_info(teams)")
            }:
                db.execute("ALTER TABLE teams ADD COLUMN last_stopped REAL")
        self.path.chmod(0o600)

    @contextlib.contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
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

    def _team(self, db, team):
        if team not in POLICY.teams:
            raise ValueError("unknown V9 team")
        db.execute("INSERT OR IGNORE INTO teams(team) VALUES(?)", (team,))
        return db.execute("SELECT * FROM teams WHERE team=?", (team,)).fetchone()

    def _elapsed(self, row):
        interval = 0 if row["running"] is None else self._segment_time(None) - row["running"]
        if interval < 0:
            raise BudgetExceeded("host clock moved backwards")
        return max(0, row["seconds"] + interval - row["credit"])

    def _research(self, row):
        if row["frozen"] or self._elapsed(row) >= 3600:
            raise BudgetExceeded("research is frozen or its shared hour is exhausted")

    def _segment_time(self, value):
        now = self.now()
        stamp = now if value is None else value
        if (
            type(now) not in (int, float)
            or not math.isfinite(now)
            or type(stamp) not in (int, float)
            or not math.isfinite(stamp)
            or stamp < 0
            or stamp > now
        ):
            raise ValueError("host segment timestamps must be finite, nonnegative and not future")
        return float(stamp)

    def start(self, team, *, started_at=None):
        with self.transaction() as db:
            row = self._team(db, team)
            stamp = self._segment_time(started_at)
            if row["last_stopped"] is not None and stamp < row["last_stopped"]:
                raise BudgetExceeded("host segment timestamp moved backwards")
            self._research(row)
            if row["running"] is not None:
                if started_at is not None and stamp != row["running"]:
                    raise ValueError("a running segment cannot change its start timestamp")
                return
            if (
                db.execute("SELECT count(*) FROM teams WHERE running IS NOT NULL").fetchone()[0]
                >= 2
            ):
                raise BudgetExceeded("both V9 CPU slots are occupied")
            db.execute("UPDATE teams SET running=? WHERE team=?", (stamp, team))

    def stop(self, team, *, ended_at=None):
        with self.transaction() as db:
            row = self._team(db, team)
            stamp = self._segment_time(ended_at)
            if row["last_stopped"] is not None and stamp < row["last_stopped"]:
                raise BudgetExceeded("host segment timestamp moved backwards")
            if row["running"] is not None:
                interval = stamp - row["running"]
                if interval < 0:
                    raise BudgetExceeded("host clock moved backwards")
                db.execute(
                    "UPDATE teams SET seconds=seconds+?, running=NULL,last_stopped=? WHERE team=?",
                    (interval, stamp, team),
                )
            elif ended_at is not None:
                db.execute("UPDATE teams SET last_stopped=? WHERE team=?", (stamp, team))

    def credit_incident(self, team, incident, seconds, reason):
        if type(seconds) not in (float, int) or not 0 < seconds <= 3600 or not reason:
            raise ValueError("a bounded organizer incident and reason are required")
        with self.transaction() as db:
            row = self._team(db, team)
            old = db.execute("SELECT * FROM incidents WHERE id=?", (incident,)).fetchone()
            if old:
                if (old["team"], old["credited_seconds"], old["reason"]) != (team, seconds, reason):
                    raise ValueError("incident identity reused")
                return
            if seconds > self._elapsed(row):
                raise ValueError("an incident cannot credit idle or previously credited time")
            db.execute("INSERT INTO incidents VALUES(?,?,?,?)", (incident, team, reason, seconds))
            db.execute("UPDATE teams SET credit=credit+? WHERE team=?", (seconds, team))

    def authorize_unknown_hold(self, epoch, *, state, clock_path):
        """Consume one independently approved host resume claim; never alter an invoice.

        Deferred integration boundary: the fixed private recovery runner authenticates
        the approval pin and actual whole-service closure before making this call.
        No participant RPC/CLI is allowed to create HostResourceEpoch.
        """
        import hashlib
        import json

        from .policy import policy_sha256
        from .verification import implementation_identity

        if type(epoch) is not HostResourceEpoch or type(epoch.authorization_json) is not str:
            raise ValueError("explicit host resource-epoch authority required")
        body = json.loads(epoch.authorization_json)
        pin = hashlib.sha256(epoch.authorization_json.encode()).hexdigest()
        entry = body.get("entry_refusal") if type(body) is dict else None
        if (
            type(entry) is not dict
            or set(entry) != {"id", "reason", "scope", "record_sha256"}
            or entry["reason"] != "outstanding_usage"
            or type(entry["id"]) is not str
            or not re.fullmatch(r"[0-9a-f]{32}", entry["id"])
            or type(entry["record_sha256"]) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", entry["record_sha256"])
            or type(entry["scope"]) is not dict
            or set(entry["scope"]) != {"thread_id", "turn_id", "compaction"}
            or entry["scope"]["compaction"] is not False
            or entry["scope"]["thread_id"] != body.get("thread_id")
        ):
            raise BudgetExceeded(
                "recovery requires its exact authenticated outstanding-usage refusal"
            )
        if (
            not re.fullmatch(r"[0-9a-f]{64}", epoch.independently_approved_sha256)
            or pin != epoch.independently_approved_sha256
            or set(body)
            != {
                "schema",
                "resource_epoch",
                "team",
                "implementation",
                "base_policy",
                "producer_implementation",
                "request",
                "closure_sha256",
                "thread_id",
                "role",
                "state_value_sha256",
                "clock_sha256",
                "charged_seconds",
                "known_tokens",
                "claim_id",
                "max_claims",
                "entry_refusal",
                "handoff_seq",
            }
            or body["schema"] != "top40-v9-host-resource-epoch-v1"
            or body["resource_epoch"] != "quarantined_unknown_hold_v1"
            or body["implementation"] != implementation_identity()
            or body["base_policy"] != policy_sha256()
            or body["role"] not in ("researcher", "engineer")
            or type(body["handoff_seq"]) is not int
            or body["handoff_seq"] < 0
            or body["max_claims"] != 1
            or type(body["max_claims"]) is not int
            or state.get("team") != body["team"]
            or state.get("role") != body["role"]
            or state.get("status") != "inference_admission_refused"
            or state.get("sessions", {}).get(body["role"]) != body["thread_id"]
            or hashlib.sha256(canonical(state)).hexdigest() != body["state_value_sha256"]
            or hashlib.sha256(Path(clock_path).read_bytes()).hexdigest() != body["clock_sha256"]
        ):
            raise BudgetExceeded("resource epoch does not bind this exact stopped lane")
        for key in ("closure_sha256", "producer_implementation", "clock_sha256"):
            if type(body[key]) is not str or not re.fullmatch(r"[0-9a-f]{64}", body[key]):
                raise ValueError("complete pinned host recovery evidence required")
        team, original = body["team"], body["request"]
        if type(original) is not dict or set(original) != {
            "id",
            "team",
            "reserved",
            "usage",
            "status",
        }:
            raise ValueError("exact original request row required")
        with self.transaction() as db:
            row = self._team(db, team)
            actual = db.execute("SELECT * FROM requests WHERE id=?", (original["id"],)).fetchone()
            if self._inference_context(db, team, body["role"]).handoff_seq != body["handoff_seq"]:
                raise BudgetExceeded(
                    "resource epoch is not this exact durable role/thread transfer"
                )
            if (
                row["running"] is not None
                or row["frozen"]
                or self._elapsed(row) != body["charged_seconds"]
                or row["tokens"] != body["known_tokens"]
                or actual is None
                or dict(actual) != original
                or original["team"] != team
                or original["status"] != "reserved"
                or original["usage"] is not None
                or db.execute("SELECT id FROM requests WHERE id=?", (entry["id"],)).fetchone()
                is not None
                or type(original["reserved"]) is not int
                or original["reserved"] <= 0
            ):
                raise BudgetExceeded("original closed ledger or unknown hold changed")
            # The original DB is snapshotted before these new append-only tables exist.
            db.execute(
                "CREATE TABLE IF NOT EXISTS resource_epochs ("
                "request_id TEXT PRIMARY KEY,team TEXT NOT NULL,body TEXT NOT NULL,"
                "authorization_sha256 TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS resource_resume_claims ("
                "claim_id TEXT PRIMARY KEY,team TEXT NOT NULL,resource_epoch TEXT NOT NULL,"
                "authorization_sha256 TEXT NOT NULL,original_state_sha256 TEXT NOT NULL,"
                "previous_status TEXT NOT NULL,authorized_status TEXT NOT NULL,"
                "entry_refusal_sha256 TEXT NOT NULL,UNIQUE(team,resource_epoch))"
            )
            # Enforce one per team/epoch even with a different claim or request identity.
            # This also records the exact approved state transition before any actor starts.
            db.execute(
                "INSERT INTO resource_resume_claims VALUES(?,?,?,?,?,?,?,?)",
                (
                    body["claim_id"],
                    team,
                    body["resource_epoch"],
                    pin,
                    body["state_value_sha256"],
                    "inference_admission_refused",
                    "between_segments",
                    entry["record_sha256"],
                ),
            )
            db.execute(
                "INSERT INTO resource_epochs VALUES(?,?,?,?)",
                (original["id"], team, epoch.authorization_json, pin),
            )
        self._resource_epoch_holds[original["id"]] = (team, original["reserved"], pin)
        return dict(
            resource_epoch=body["resource_epoch"],
            authorization_sha256=pin,
            original_request_id=original["id"],
            held_unknown=original["reserved"],
            claim_id=body["claim_id"],
            resumed_thread=body["thread_id"],
            previous_status="inference_admission_refused",
            authorized_status="between_segments",
            original_state_value_sha256=body["state_value_sha256"],
            entry_refusal_sha256=entry["record_sha256"],
        )

    def _inference_resources(self, db, team):
        """Read active reservations separately from exact approved historical unknown holds."""
        import hashlib
        import json

        rows = [dict(r) for r in db.execute("SELECT * FROM requests WHERE team=?", (team,))]
        held_ids = set()
        for request in rows:
            configured = self._resource_epoch_holds.get(request["id"])
            if configured is None:
                continue
            saved = db.execute(
                "SELECT * FROM resource_epochs WHERE request_id=?", (request["id"],)
            ).fetchone()
            if (
                saved is None
                or configured[0] != team
                or request["reserved"] != configured[1]
                or saved["authorization_sha256"] != configured[2]
                or hashlib.sha256(saved["body"].encode()).hexdigest() != configured[2]
            ):
                raise BudgetExceeded("resource epoch binding changed")
            original = json.loads(saved["body"])["request"]
            if request["status"] == "reserved":
                if request != original or request["usage"] is not None:
                    raise BudgetExceeded("unknown held request changed")
                held_ids.add(request["id"])
        pending = [r for r in rows if r["status"] == "reserved"]
        total = sum(r["reserved"] for r in pending)
        held = sum(r["reserved"] for r in pending if r["id"] in held_ids)
        return dict(
            total=total,
            active=total - held,
            held=held,
            held_ids=frozenset(held_ids),
            overrun=any(r["status"] == "overrun" for r in rows),
        )

    def reserve_inference(self, team, request_id, *, input_bound, maximum_output):
        status, _ = self._reserve_inference(
            team, request_id, input_bound=input_bound, maximum_output=maximum_output
        )
        return status

    def _inference_context(self, db, team, role):
        if role not in ("researcher", "engineer"):
            raise ValueError("a research actor role is required")
        latest = db.execute(
            "SELECT * FROM handoffs WHERE team=? ORDER BY seq DESC LIMIT 1", (team,)
        ).fetchone()
        if latest is None:
            if role != "researcher":
                raise InferenceRoleClosed("research actor has no assigned handoff")
            return InferenceContext(team, role, 0)
        if not latest["consumed"] or latest["role"] != role:
            raise InferenceRoleClosed("research actor handoff is pending or assigned elsewhere")
        return InferenceContext(team, role, latest["seq"])

    def inference_context(self, team, role):
        """Bind host launch authority, never participant/provider-supplied role metadata."""
        with self.transaction() as db:
            row = self._team(db, team)
            self._research(row)
            if row["running"] is None:
                raise BudgetExceeded("research clock is not running")
            return self._inference_context(db, team, role)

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
        """Reserve the full requested output atomically, or refuse before provider access."""
        if type(maximum_output) is not int or maximum_output <= 0:
            raise ValueError("positive maximum output required")
        if type(context) is not InferenceContext or context.team != team:
            raise ValueError("inference context belongs to a different host actor")
        if maintenance_scope is not None:
            if (
                type(maintenance_scope) is not dict
                or set(maintenance_scope) != {"thread_id", "turn_id", "compaction"}
                or maintenance_scope["compaction"] is not False
                or not re.fullmatch(r"[0-9a-f]{32}", request_id)
            ):
                raise ValueError("maintenance requires an exact host ordinary request scope")
            for key in ("thread_id", "turn_id"):
                value = maintenance_scope[key]
                if type(value) is not str or str(uuid.UUID(value)) != value:
                    raise ValueError("maintenance requires canonical native scope identities")
        status, admitted = self._reserve_inference(
            team,
            request_id,
            input_bound=input_bound,
            maximum_output=maximum_output,
            clip_output=True,
            context=context,
            maintenance_scope=maintenance_scope,
            prepare_input=prepare_input,
        )
        # Raising after the transaction commits preserves the one-use claim across crashes.
        if status in ("input_bound_exceeds_remaining", "output_headroom_exceeds_remaining"):
            raise InferenceContextPressure(status, remaining_tokens=admitted)
        return admitted

    def _reserve_inference(
        self,
        team,
        request_id,
        *,
        input_bound,
        maximum_output,
        clip_output=False,
        context=None,
        maintenance_scope=None,
        prepare_input=None,
    ):
        if any(type(x) is not int or x < 0 for x in (input_bound, maximum_output)):
            raise ValueError("token bounds must be nonnegative integers")
        reserved = input_bound + maximum_output
        if not reserved:
            raise ValueError("empty inference reservation")
        if prepare_input is not None and (
            not clip_output or context is None or not callable(prepare_input)
        ):
            raise ValueError("input preparation requires host-scoped atomic admission")
        with self.transaction() as db:
            row = self._team(db, team)
            resources = self._inference_resources(db, team)
            remaining = max(
                0, POLICY.evidence.input_output_tokens - row["tokens"] - resources["total"]
            )

            def refuse(reason, message):
                if clip_output:
                    raise InferenceAdmissionRefused(reason, remaining_tokens=remaining)
                raise BudgetExceeded(message)

            try:
                self._research(row)
            except BudgetExceeded:
                if clip_output:
                    refuse("research_closed", "research is frozen or its shared hour is exhausted")
                raise
            if row["running"] is None:
                refuse("research_not_running", "research clock is not running")
            if context is not None:
                if type(context) is not InferenceContext or context.team != team:
                    raise ValueError("inference context belongs to a different host actor")
                if self._inference_context(db, team, context.role) != context:
                    raise InferenceRoleClosed("research actor's handoff epoch is closed")
            if db.execute(
                "SELECT count(*) FROM requests WHERE team=? AND status='overrun'", (team,)
            ).fetchone()[0]:
                refuse("reservation_overrun", "unresolved provider reservation overrun")
            old = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if old:
                if clip_output:
                    raise ValueError("admission requires a new inference request identity")
                if (old["team"], old["reserved"]) != (team, reserved):
                    raise ValueError("request identity reused")
                return old["status"], maximum_output
            if resources["active"]:
                refuse(
                    "outstanding_usage", "reconcile unknown or outstanding inference usage first"
                )
            if prepare_input is not None:
                # The host derives and counts its informational packet from this exact pre-
                # reservation state. No other request or reconciliation can interleave here.
                input_bound = prepare_input(
                    dict(
                        settled_used=row["tokens"],
                        reserved_before=resources["total"],
                        remaining_before=remaining,
                        limit=POLICY.evidence.input_output_tokens,
                    )
                )
                if type(input_bound) is not int or input_bound < 0:
                    raise ValueError("prepared input bound must be a nonnegative integer")
            if clip_output:
                reason = (
                    "input_bound_exceeds_remaining"
                    if remaining <= input_bound
                    else "output_headroom_exceeds_remaining"
                    if input_bound + maximum_output > remaining
                    else None
                )
                if reason is not None:
                    if maintenance_scope is not None:
                        changed = db.execute(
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
                        if changed:
                            return reason, remaining
                    refuse(reason, "inference token ceiling cannot reserve the requested output")
                reserved = input_bound + maximum_output
            if row["tokens"] + resources["total"] + reserved > POLICY.evidence.input_output_tokens:
                raise BudgetExceeded("inference token ceiling exhausted")
            db.execute(
                "INSERT INTO requests VALUES(?,?,?,NULL,'reserved')", (request_id, team, reserved)
            )
        return "reserved", maximum_output

    def reconcile_inference(self, request_id, *, input_tokens, output_tokens):
        # Input includes cached input; reasoning already in output is never added twice.
        if any(type(x) is not int or x < 0 for x in (input_tokens, output_tokens)):
            raise ValueError("complete provider usage is required")
        usage = input_tokens + output_tokens
        with self.transaction() as db:
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                raise ValueError("unknown inference reservation")
            if row["status"] != "reserved":
                if row["usage"] != usage:
                    raise ValueError("usage reconciliation changed")
                return
            db.execute(
                "UPDATE requests SET usage=?, status=? WHERE id=?",
                (usage, "overrun" if usage > row["reserved"] else "complete", request_id),
            )
            db.execute("UPDATE teams SET tokens=tokens+? WHERE team=?", (usage, row["team"]))
        if usage > row["reserved"]:
            raise BudgetExceeded("provider exceeded the reserved bound; recorded as an incident")

    def preregister(self, team, specification):
        if set(specification) != {"hypothesis", "falsifier", "robustness", "ablations"}:
            raise ValueError("preregister hypothesis, falsifier, four robustness and two ablations")
        if len(specification["robustness"]) != 4 or len(specification["ablations"]) != 2:
            raise ValueError("four robustness rules and two ablations are required")
        body = canonical(specification).decode()
        with self.transaction() as db:
            row = self._team(db, team)
            self._research(row)
            if db.execute("SELECT count(*) FROM configurations WHERE team=?", (team,)).fetchone()[
                0
            ]:
                raise BudgetExceeded("preregistration must precede performance feedback")
            if row["prereg"] not in (None, body):
                raise ValueError("preregistration is immutable")
            db.execute("UPDATE teams SET prereg=? WHERE team=?", (body, team))

    def handoff(self, team, role, message):
        if (
            role not in ("researcher", "engineer")
            or not isinstance(message, str)
            or not 0 < len(message) <= 8192
        ):
            raise ValueError("bounded handoff to one team role required")
        with self.transaction() as db:
            row = self._team(db, team)
            self._research(row)
            db.execute(
                "INSERT INTO handoffs(team,role,message) VALUES(?,?,?)", (team, role, message)
            )

    def take_handoff(self, team):
        with self.transaction() as db:
            self._team(db, team)
            row = db.execute(
                "SELECT * FROM handoffs WHERE team=? AND consumed=0 ORDER BY seq LIMIT 1", (team,)
            ).fetchone()
            if row is None:
                return None
            db.execute("UPDATE handoffs SET consumed=1 WHERE seq=?", (row["seq"],))
            return dict(row)

    def approve_preregistration(self, team, review):
        if not isinstance(review, str) or not review.strip():
            raise ValueError("host review evidence is required")
        with self.transaction() as db:
            row = self._team(db, team)
            if row["prereg"] is None:
                raise ValueError("no preregistered rules to review")
            db.execute(
                "INSERT INTO approvals VALUES(?,?,?) ON CONFLICT(team) DO UPDATE SET "
                "specification=excluded.specification,review=excluded.review",
                (team, row["prereg"], review),
            )

    def admit_request(self, team, size):
        if type(size) is not int or not 0 <= size <= 1048576:
            raise BudgetExceeded("request byte envelope")
        with self.transaction() as db:
            self._team(db, team)
            row = db.execute("SELECT * FROM service_usage WHERE team=?", (team,)).fetchone()
            now = self.now()
            tokens = 8.0 if row is None else min(8.0, row["tokens"] + max(0, now - row["last"]) * 4)
            count = 0 if row is None else row["requests"]
            used = 0 if row is None else row["bytes"]
            if tokens < 1 or count >= 32000 or used + size > 256 * 1024 * 1024:
                raise BudgetExceeded("host transport quota exhausted")
            db.execute(
                "INSERT INTO service_usage VALUES(?,?,?,?,?) ON CONFLICT(team) DO UPDATE SET "
                "requests=excluded.requests,bytes=excluded.bytes,tokens=excluded.tokens,last=excluded.last",
                (team, count + 1, used + size, tokens - 1, now),
            )

    def begin_configuration(self, team, identity, kind):
        limits = {"baseline": 1, "main": 5, "robustness": 4, "ablation": 2}
        if kind not in limits:
            raise ValueError("unknown configuration kind")
        with self.transaction() as db:
            row = self._team(db, team)
            old = db.execute(
                "SELECT * FROM configurations WHERE team=? AND identity=?", (team, identity)
            ).fetchone()
            if old and kind in ("robustness", "ablation") and old["kind"] != kind:
                if (
                    kind == "ablation"
                    and old["kind"] == "baseline"
                    and old["status"] == "complete"
                    and old["result"] is not None
                    and row["frozen"]
                    and row["main"]
                    and row["main"] != identity
                    and row["prereg"] is not None
                ):
                    approval = db.execute(
                        "SELECT specification FROM approvals WHERE team=?", (team,)
                    ).fetchone()
                    if approval is not None and approval["specification"] == row["prereg"]:
                        # Exact baseline replay retains its paid ticket and identity.
                        return dict(old)
                raise BudgetExceeded(
                    "diagnostic performance was already consumed under another category"
                )
            if old and old["status"] == "complete":
                return dict(old)
            if old:
                if kind in ("baseline", "main"):
                    self._research(row)
                    if row["running"] is None:
                        raise BudgetExceeded("research clock is stopped")
                elif not row["frozen"]:
                    raise BudgetExceeded("diagnostics require frozen main")
                return dict(old)
            approval = db.execute(
                "SELECT specification FROM approvals WHERE team=?", (team,)
            ).fetchone()
            if (
                row["prereg"] is None
                or approval is None
                or approval["specification"] != row["prereg"]
            ):
                raise BudgetExceeded(
                    "organizer-approved preregistration is required before evaluation"
                )
            if kind in ("baseline", "main"):
                self._research(row)
                if row["running"] is None:
                    raise BudgetExceeded("research clock is not running")
            elif not row["frozen"]:
                raise BudgetExceeded("diagnostics require an immutable main freeze")
            count = db.execute(
                "SELECT count(*) FROM configurations WHERE team=? AND kind=?", (team, kind)
            ).fetchone()[0]
            if count >= limits[kind]:
                raise BudgetExceeded(f"{kind} configuration ceiling exhausted")
            db.execute(
                "INSERT INTO configurations VALUES(?,?,?,'begun',NULL)", (team, identity, kind)
            )
            return {"identity": identity, "kind": kind, "status": "begun", "result": None}

    def finish_configuration(self, team, identity, result):
        body = canonical(result).decode()
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM configurations WHERE team=? AND identity=?", (team, identity)
            ).fetchone()
            if row is None:
                raise ValueError("evaluation has no durable ticket")
            if row["result"] not in (None, body):
                raise ValueError("a completed evaluation cannot be rewritten")
            db.execute(
                "UPDATE configurations SET status='complete',result=? WHERE team=? AND identity=?",
                (body, team, identity),
            )

    def freeze(self, team, identity):
        with self.transaction() as db:
            row = self._team(db, team)
            if row["frozen"]:
                if row["main"] != identity:
                    raise BudgetExceeded("chosen main is immutable")
                return
            candidate = db.execute(
                "SELECT kind,status FROM configurations WHERE team=? AND identity=?",
                (team, identity),
            ).fetchone()
            if (
                candidate is None
                or candidate["kind"] not in ("baseline", "main")
                or candidate["status"] != "complete"
            ):
                raise ValueError("freeze requires a completed baseline or main")
            resources = self._inference_resources(db, team)
            if resources["active"] or resources["overrun"]:
                raise BudgetExceeded("freeze requires no active or unapproved unknown usage")
            # Approved held usage stays reserved through freeze; this is not settlement.
            # Expiry may freeze a previously completed main, but grants no further research.
            ended = self._segment_time(None) if row["running"] is not None else row["last_stopped"]
            if row["running"] is not None and ended < row["running"]:
                raise BudgetExceeded("host clock moved backwards")
            seconds = row["seconds"] + (0 if row["running"] is None else ended - row["running"])
            db.execute(
                "UPDATE teams SET main=?,frozen=1,seconds=?,running=NULL,last_stopped=? "
                "WHERE team=?",
                (identity, seconds, ended, team),
            )

    def status(self, team):
        with self.transaction() as db:
            row = self._team(db, team)
            resources = self._inference_resources(db, team)
            pending = resources["total"]
            counts = dict(
                db.execute(
                    "SELECT kind,count(*) FROM configurations WHERE team=? GROUP BY kind", (team,)
                )
            )
            return {
                "team": team,
                "active_seconds": self._elapsed(row),
                "tokens_used": row["tokens"],
                "tokens_reserved": pending,
                "tokens_reserved_active": resources["active"],
                "tokens_quarantined_unknown": resources["held"],
                "inference_overrun": resources["overrun"],
                "configurations": counts,
                "main": row["main"],
                "frozen": bool(row["frozen"]),
                "running": row["running"] is not None,
                "preregistered": row["prereg"] is not None,
            }
