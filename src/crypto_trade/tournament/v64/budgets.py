"""V14 research clocks and metering, with mandatory diagnostics inside the original tickets."""

from __future__ import annotations

import dataclasses
import json
from collections import Counter
from types import SimpleNamespace

from crypto_trade.tournament.v9.artifacts import canonical, digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v10.budgets import ResearchLedger as SharedLedger

from .design import validate_design
from .paths import private_root


@dataclasses.dataclass(frozen=True)
class ResearchLimits:
    rounds: int
    active_seconds: int
    round_seconds: int
    configurations: int
    tokens: None = None


class ResearchLedger(SharedLedger):
    """Reuse accounting, never an older edition's identities, registrations or recovery grants."""

    edition = "top40-v64"
    path_guard = staticmethod(private_root)

    @staticmethod
    def owned_artifact(entry, *, synthetic=False):
        from .release import artifact

        return artifact(entry, synthetic=synthetic)

    def __init__(self, root, *, design, binding, synthetic=False, **kwargs):
        design = validate_design(design)
        quantities = design["research_budget"]
        limits = ResearchLimits(
            rounds=quantities["rounds"],
            active_seconds=quantities["active_seconds_per_team"],
            round_seconds=quantities["active_seconds_per_round"],
            configurations=quantities["evaluation_tickets_per_team"],
        )
        self.engine_policy = SimpleNamespace(
            teams=tuple(assignment["team"] for assignment in design["roster"]["assignments"])
        )
        self.minimum_diagnostics = quantities["mandatory_diagnostic_tickets"]
        super().__init__(
            root,
            limits=limits,
            binding=dict(design=digest(design), execution=binding),
            synthetic=synthetic,
            **kwargs,
        )
        with self.transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS diagnostic_plans("
                "team TEXT NOT NULL, round INTEGER NOT NULL, identity TEXT NOT NULL, "
                "specification TEXT NOT NULL, status TEXT NOT NULL, "
                "PRIMARY KEY(team,round,identity))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS assessments("
                "team TEXT NOT NULL, round INTEGER NOT NULL, identity TEXT NOT NULL, "
                "sha256 TEXT NOT NULL, PRIMARY KEY(team,round,identity))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS ticket_replays("
                "team TEXT NOT NULL, round INTEGER NOT NULL, identity TEXT NOT NULL, "
                "proof TEXT NOT NULL, consumed INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY(team,round,identity))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS budget_expirations("
                "team TEXT NOT NULL, round INTEGER NOT NULL, identity TEXT NOT NULL, "
                "proof TEXT NOT NULL, "
                "PRIMARY KEY(team,round,identity))"
            )

    def register_plan(self, team, number, specification):
        """Reserve every distinct planned replay before any main performance feedback."""
        if (
            type(specification) is not dict
            or set(specification) != {"registration", "configurations"}
            or type(specification["configurations"]) is not list
        ):
            raise ValueError("a complete immutable diagnostic configuration plan is required")
        entries = specification["configurations"]
        kinds = ("main", "robustness", "ablation", "simple", "negative")
        for entry in entries:
            if (
                type(entry) is not dict
                or set(entry) != {"identity", "kind"}
                or entry["kind"] not in kinds
                or type(entry["identity"]) is not str
                or len(entry["identity"]) != 64
                or any(char not in "0123456789abcdef" for char in entry["identity"])
            ):
                raise ValueError("plan entries must name exact V14 replay identities and kinds")
        if len({entry["identity"] for entry in entries}) != len(entries):
            raise ValueError("a plan counts distinct configurations once")
        if sum(entry["kind"] == "main" for entry in entries) != 1:
            raise ValueError("one frozen main configuration is required")
        if sum(entry["kind"] == "robustness" for entry in entries) != 4:
            raise ValueError("four distinct preregistered parameter variants are required")
        if not {"ablation", "simple", "negative"} <= {entry["kind"] for entry in entries}:
            raise ValueError("economic comparators are mandatory diagnostic tickets")
        if self.minimum_diagnostics is None or len(entries) - 1 < self.minimum_diagnostics:
            raise ValueError("freeze a sufficient mandatory diagnostic reserve in the V14 design")
        identity = digest(specification)
        body = canonical(specification).decode()
        with self.transaction() as db:
            self._research(db, self._row(db, team, number))
            existing = db.execute(
                "SELECT * FROM diagnostic_plans WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if existing:
                if existing["specification"] != body:
                    raise ValueError("diagnostic plan changed")
                return identity
            if db.execute(
                "SELECT 1 FROM diagnostic_plans "
                "WHERE team=? AND round=? AND status NOT IN ('complete','incomplete_budget','abandoned')",
                (team, number),
            ).fetchone():
                # Scope this to the round. An unscoped check let one stuck plan refuse every
                # evaluation of every later round, which ended a whole series with no feedback.
                raise BudgetExceeded(
                    "this round already has an unfinished diagnostic plan; re-submit the same "
                    "candidate to complete it, or wait for the next round"
                )
            for entry in entries:
                # Work abandoned at a deadline is terminal, and work inside a closed round can
                # never be recovered. Either way it must not block this candidate forever: a
                # single interrupted replay used to refuse every later evaluation of the same
                # source, which ended a series with three rounds and no assessment at all.
                unfinished = db.execute(
                    "SELECT t.round,t.kind FROM tickets t "
                    "JOIN rounds r ON r.team=t.team AND r.number=t.round "
                    "WHERE t.team=? AND t.identity=? "
                    "AND t.status NOT IN ('complete','cached','abandoned') "
                    "AND r.closed=0",
                    (team, entry["identity"]),
                ).fetchall()
                if any(
                    row["round"] != number or row["kind"] != entry["kind"] for row in unfinished
                ):
                    raise BudgetExceeded(
                        "an unfinished original ticket requires canonical recovery "
                        "in its original round and role"
                    )
            used = {
                row[0]
                for row in db.execute("SELECT DISTINCT identity FROM tickets WHERE team=?", (team,))
            }
            for old_plan in db.execute(
                "SELECT specification FROM diagnostic_plans WHERE team=?", (team,)
            ):
                used.update(
                    entry["identity"] for entry in json.loads(old_plan[0])["configurations"]
                )
            needed = {entry["identity"] for entry in entries}
            if len(used | needed) > self.limits.configurations:
                raise BudgetExceeded("reserve every mandated replay within the frozen ticket budget")
            db.execute(
                "INSERT INTO diagnostic_plans VALUES(?,?,?,?,?)",
                (team, number, identity, body, "pending"),
            )
        return identity

    def begin_configuration(self, team, number, identity, kind):
        with self.transaction() as db:
            self._research(db, self._row(db, team, number))
            plan = db.execute(
                "SELECT specification FROM diagnostic_plans "
                "WHERE team=? AND round=? AND status='pending'",
                (team, number),
            ).fetchone()
            if (
                plan is None
                or {"identity": identity, "kind": kind} not in json.loads(plan[0])["configurations"]
            ):
                raise BudgetExceeded("no free evaluations outside the committed diagnostic plan")
            old = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if old:
                if old["status"] == "abandoned":
                    # terminated at the deadline: this round may run the candidate from scratch
                    db.execute(
                        "UPDATE tickets SET status='begun', result_sha256=NULL "
                        "WHERE team=? AND round=? AND identity=?",
                        (team, number, identity),
                    )
                    return dict(identity=identity, kind=kind, status="begun", result_sha256=None)
                if old["status"] not in ("complete", "cached"):
                    if old["kind"] != kind:
                        raise BudgetExceeded("original unfinished ticket category cannot change")
                    replay = db.execute(
                        "SELECT * FROM ticket_replays WHERE team=? AND round=? AND identity=?",
                        (team, number, identity),
                    ).fetchone()
                    if replay is not None and not replay["consumed"]:
                        from .recovery import validate_fault_witness

                        validate_fault_witness(self, json.loads(replay["proof"]))
                        if db.execute(
                            "SELECT 1 FROM tickets WHERE status='begun' "
                            "AND NOT(team=? AND round=? AND identity=?)",
                            (team, number, identity),
                        ).fetchone():
                            raise BudgetExceeded("another original evaluation is still active")
                        db.execute(
                            "UPDATE ticket_replays SET consumed=1 "
                            "WHERE team=? AND round=? AND identity=?",
                            (team, number, identity),
                        )
                        db.execute(
                            "UPDATE tickets SET status='begun' "
                            "WHERE team=? AND round=? AND identity=?",
                            (team, number, identity),
                        )
                        return dict(old) | dict(status="begun", attempt=1)
                    raise BudgetExceeded(
                        "original failed or unfinished ticket requires canonical recovery"
                    )
                return dict(old)
            if db.execute("SELECT 1 FROM tickets WHERE status='begun'").fetchone():
                raise BudgetExceeded("the single CPU evaluation slot is occupied or interrupted")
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

    def terminate_round_at_deadline(self, team, number, *, force=False):
        """An unfinished replay must not leave the round unclosable.

        ``close_round`` refuses while any ticket is ``begun``, so one replay left open either by
        the clock or by the end of the participant's turn made the round impossible to close and
        every later round unreachable: round 1 of release 2f39e578 ended at 5,176 of 5,400 seconds
        with a robustness replay in flight, produced an assessment, and still refused round 2.

        Callers outside the round's own close path must still prove the genuine deadline; the
        coordinator closing a finished round passes ``force`` because the round is over either way.
        """
        if not force and not self.clock_exhausted(team, number):
            raise ValueError("only the original research deadline can terminate a round")
        with self.transaction() as db:
            db.execute(
                "UPDATE tickets SET status='abandoned' "
                "WHERE team=? AND round=? AND status='begun'",
                (team, number),
            )
            db.execute(
                "UPDATE diagnostic_plans SET status='incomplete_budget' "
                "WHERE team=? AND round=? AND status='pending'",
                (team, number),
            )

    def abandon_pending_plan(self, team, number):
        """Release a plan whose execution failed, so one fault cannot end the edition.

        A failed evaluate produces no feedback, so the participant has nothing to shop with; but
        leaving its plan pending refused every later evaluation in every later round.
        """
        with self.transaction() as db:
            db.execute(
                "UPDATE diagnostic_plans SET status='abandoned' "
                "WHERE team=? AND round=? "
                "AND status NOT IN ('complete','abandoned','incomplete_budget')",
                (team, number),
            )

    def _clock_log(self):
        return self.__dict__.setdefault("_clock_checkpoints", {})

    def pause_round_clock(self, team, number):
        """Remember the research time accrued before the host starts measuring.

        ``running`` stays set on purpose: the ledger reads a NULL ``running`` as a stopped round
        ("research is closed, stopped or exhausted"), which refused every evaluation that tried to
        check its own budget mid-replay.
        """
        with self.transaction() as db:
            row = self._row(db, team, number)
            if row["running"] is not None and not row["closed"]:
                self._clock_log()[(team, number)] = self._round_seconds(db, row)

    def resume_round_clock(self, team, number):
        """Re-anchor the clock so the measurement interval is not charged to the team."""
        accrued = self._clock_log().pop((team, number), None)
        if accrued is None:
            return
        with self.transaction() as db:
            row = self._row(db, team, number)
            if row["closed"]:
                return
            stamp = self._stamp()
            db.execute(
                "UPDATE rounds SET seconds=?, running=?, last_time=? WHERE team=? AND number=?",
                (accrued, stamp, stamp, team, number),
            )

    def round_closed(self, team, number):
        """Whether this round is already closed, so a terminal path closes it exactly once."""
        with self.transaction() as db:
            return bool(self._row(db, team, number)["closed"])

    def reset_untouched_round(self, team, number):
        """Clear the auto-created clock of a round that has done no work.

        ``_row()`` creates a rounds row with ``running`` set, which makes the coordinator bail
        with "recovery_required" before launching the jail, so the clock is cleared first. It must
        only happen while the round is untouched: clearing unconditionally wiped a round that had
        already evaluated three candidates and credited 0 of its 5,400 seconds.
        """
        with self.transaction() as db:
            db.execute(
                "UPDATE rounds SET running = NULL, last_time = NULL, seconds = 0.0 "
                "WHERE team = ? AND number = ? AND closed = 0 AND last_time IS NULL "
                "AND seconds = 0.0 "
                "AND NOT EXISTS (SELECT 1 FROM tickets "
                "                WHERE tickets.team = rounds.team AND tickets.round = rounds.number)",
                (team, number),
            )

    def complete_plan(self, team, number, identity, *, numerical_only=False):
        """Close a plan. A fail-fast plan only had to finish its main replay.

        When the main fails its own numerical gates the candidate is ineligible whatever the
        comparators say, so requiring all eight replays would make the fail-fast path impossible
        to close and hand the round back to the same one-candidate, one-hour cycle.
        """
        with self.transaction() as db:
            plan = db.execute(
                "SELECT * FROM diagnostic_plans WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if plan is None:
                raise ValueError("unknown diagnostic plan")
            entries = json.loads(plan["specification"])["configurations"]
            for entry in (entries[:1] if numerical_only else entries):
                ticket = db.execute(
                    "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                    (team, number, entry["identity"]),
                ).fetchone()
                if ticket is None or ticket["status"] not in ("complete", "cached"):
                    raise BudgetExceeded(
                        "all mandatory measured diagnostics must finish before feedback"
                    )
            if numerical_only:
                for entry in entries[1:]:
                    db.execute(
                        "UPDATE tickets SET status='not_run' "
                        "WHERE team=? AND round=? AND identity=? "
                        "AND status NOT IN ('complete','cached')",
                        (team, number, entry["identity"]),
                    )
            db.execute(
                "UPDATE diagnostic_plans SET status='complete' "
                "WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            )

    def check_active(self, team, number):
        with self.transaction() as db:
            self._research(db, self._row(db, team, number))

    def clock_exhausted(self, team, number):
        with self.transaction() as db:
            row = self._row(db, team, number)
            return (
                self._seconds(db, team) >= self.limits.active_seconds
                or self._round_seconds(db, row) >= self.limits.round_seconds
            )

    def remaining_round_seconds(self, team, number):
        """Seconds left on this round's clock.

        A long organizer-side operation (a training replay) must fit before the deadline, so the
        admission check needs the remaining time and not only "exhausted or not".
        """
        with self.transaction() as db:
            row = self._row(db, team, number)
            return max(0.0, self.limits.round_seconds - self._round_seconds(db, row))

    def finish_budget_attempt(self, team, number, error):
        if not getattr(error, "deadline_expired", False) or not self.clock_exhausted(team, number):
            raise ValueError(
                "only the genuine original research deadline can terminate incomplete work"
            )
        with self.transaction() as db:
            row = self._row(db, team, number)
            plans = db.execute(
                "SELECT * FROM diagnostic_plans WHERE team=? AND round=? AND status='pending'",
                (team, number),
            ).fetchall()
            for plan in plans:
                specification = json.loads(plan["specification"])
                for main in (
                    entry for entry in specification["configurations"] if entry["kind"] == "main"
                ):
                    from .evidence import _read

                    integrity = self.root.parent / "integrity" / team / main["identity"]
                    for admission in integrity.glob("cost-*-started.json"):
                        prefix = admission.name.removesuffix("-started.json")
                        if (integrity / (prefix + ".json")).exists():
                            continue
                        replay = integrity / (prefix + "-replay-1")
                        failure = (
                            replay / "failed.json"
                            if (replay / "started.json").exists()
                            else integrity / (prefix + "-failed.json")
                        )
                        if not failure.exists() or not _read(failure.parent, failure.name)[0].get(
                            "deadline_expired"
                        ):
                            raise BudgetExceeded(
                                "an unresolved integrity operation cannot be relabelled "
                                "as budget exhaustion"
                            )
                for entry in specification["configurations"]:
                    ticket = db.execute(
                        "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                        (team, number, entry["identity"]),
                    ).fetchone()
                    if ticket is not None and ticket["status"] in ("begun", "failed"):
                        if ticket["identity"] != getattr(error, "ticket_identity", None):
                            raise BudgetExceeded(
                                "an original operating fault cannot be relabelled "
                                "as budget exhaustion"
                            )
                        from .evidence import _read

                        directory = self.path_guard(
                            self.root.parent / "numerical" / team / ticket["identity"],
                            synthetic=self.synthetic,
                        )
                        for filename in ("failed.json", "replay-1/failed.json"):
                            if (directory / filename).exists():
                                failure, _ = _read(directory, filename)
                                if failure.get("error_type") != "BudgetExceeded":
                                    raise BudgetExceeded(
                                        "an original operating fault cannot be relabelled "
                                        "as budget exhaustion"
                                    )
                        proof = canonical(
                            dict(
                                schema="top40-v64-original-budget-expiration-v1",
                                binding=json.loads(self._clock_binding),
                                error=str(error),
                                ticket=dict(ticket),
                                round_before=dict(row),
                                source_replacement_allowed=False,
                                eligibility=False,
                            )
                        ).decode()
                        db.execute(
                            "INSERT OR IGNORE INTO budget_expirations VALUES(?,?,?,?)",
                            (team, number, entry["identity"], proof),
                        )
                        if ticket["status"] == "begun":
                            db.execute(
                                "UPDATE tickets SET status='failed' "
                                "WHERE team=? AND round=? AND identity=?",
                                (team, number, entry["identity"]),
                            )
                db.execute(
                    "UPDATE diagnostic_plans SET status='incomplete_budget' "
                    "WHERE team=? AND round=? AND identity=?",
                    (team, number, plan["identity"]),
                )
            self._stop(db, row)

    def retain_assessment(self, team, number, identity, sha256):
        with self.transaction() as db:
            self._row(db, team, number)
            old = db.execute(
                "SELECT sha256 FROM assessments WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if old and old[0] != sha256:
                raise ValueError("original V14 assessment cannot change")
            db.execute(
                "INSERT OR IGNORE INTO assessments VALUES(?,?,?,?)",
                (team, number, identity, sha256),
            )

    def assessment_identity(self, team, number, identity):
        with self.transaction() as db:
            row = db.execute(
                "SELECT sha256 FROM assessments WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if row is None:
                raise ValueError("no organizer-published V14 assessment exists")
            return row[0]

    def freeze_main(self, team, number, identity):
        with self.transaction() as db:
            row = self._row(db, team, number)
            chosen = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            declared_main = any(
                {"identity": identity, "kind": "main"} in json.loads(plan[0])["configurations"]
                for plan in db.execute(
                    "SELECT specification FROM diagnostic_plans "
                    "WHERE team=? AND round=? AND status='complete'",
                    (team, number),
                )
            )
            if (
                row["closed"]
                or row["main"] not in (None, identity)
                or chosen is None
                or chosen["status"] not in ("complete", "cached")
                or not declared_main
            ):
                raise BudgetExceeded(
                    "main freeze requires one immutable completed V14 candidate plan"
                )
            if self._resources(db, team, active_only=True)[1] or self._overrun(db, team):
                raise BudgetExceeded("inference must close before source freeze")
            self._stop(db, row)
            db.execute(
                "UPDATE rounds SET main=? WHERE team=? AND number=?", (identity, team, number)
            )

    def snapshot(self, team):
        """Describe V14 kinds and every original round, including rounds not yet admitted."""
        if team not in self.teams:
            raise ValueError("unknown V14 participant or organizer canary")
        history, kinds, statuses, identities, completed = [], Counter(), Counter(), set(), {}
        reserved_configurations = set()
        with self.transaction() as db:
            for number in range(1, self.limits.rounds + 1):
                row = db.execute(
                    "SELECT * FROM rounds WHERE team=? AND number=?", (team, number)
                ).fetchone()
                requests = [
                    dict(value)
                    for value in db.execute(
                        "SELECT * FROM requests WHERE team=? AND round=? ORDER BY rowid",
                        (team, number),
                    )
                ]
                tickets = [
                    dict(value)
                    for value in db.execute(
                        "SELECT identity,kind,status,result_sha256 FROM tickets "
                        "WHERE team=? AND round=? ORDER BY rowid",
                        (team, number),
                    )
                ]
                for ticket in tickets:
                    kinds[ticket["kind"]] += 1
                    statuses[ticket["status"]] += 1
                    identities.add(ticket["identity"])
                    if ticket["status"] in ("complete", "cached"):
                        old = completed.get(ticket["identity"])
                        if old not in (None, ticket["result_sha256"]):
                            raise ValueError("one V14 execution identity cannot change its result")
                        completed[ticket["identity"]] = ticket["result_sha256"]
                plans = []
                for plan in db.execute(
                    "SELECT * FROM diagnostic_plans WHERE team=? AND round=? ORDER BY rowid",
                    (team, number),
                ):
                    specification = json.loads(plan["specification"])
                    by_identity = {ticket["identity"]: ticket for ticket in tickets}
                    reserved_configurations.update(
                        entry["identity"] for entry in specification["configurations"]
                    )
                    plans.append(
                        dict(
                            identity=plan["identity"],
                            status=plan["status"],
                            registration=specification["registration"],
                            configurations=[
                                entry
                                | dict(
                                    status=by_identity.get(entry["identity"], {}).get(
                                        "status", "not_run"
                                    )
                                )
                                for entry in specification["configurations"]
                            ],
                        )
                    )
                history.append(
                    dict(
                        round=number,
                        team=team,
                        status="not_run"
                        if row is None
                        else "closed"
                        if row["closed"]
                        else "running"
                        if row["running"] is not None
                        else "stopped",
                        active_seconds=0.0 if row is None else self._round_seconds(db, row),
                        main=None if row is None else row["main"],
                        requests=requests,
                        tickets=tickets,
                        diagnostic_plans=plans,
                        tokens_used=sum(value["used"] or 0 for value in requests),
                        tokens_reserved=sum(
                            value["reserved"] for value in requests if value["status"] != "settled"
                        ),
                    )
                )
            replays = []
            for replay in db.execute(
                "SELECT * FROM ticket_replays WHERE team=? ORDER BY round,identity", (team,)
            ):
                descriptor = json.loads(replay["proof"])
                raw = json.loads(
                    self.owned_artifact(descriptor, synthetic=self.synthetic).read_text()
                )
                replays.append(
                    dict(
                        round=replay["round"],
                        identity=replay["identity"],
                        original_status=raw["original_ticket"]["status"],
                        consumed=bool(replay["consumed"]),
                        evidence=descriptor,
                    )
                )
            used, reserved, unknown = self._resources(db, team)
            active_reserved = self._resources(db, team, active_only=True)[1]
            quarantined = sorted(self._quarantined(db, team))
            expirations = [
                json.loads(value[0])
                for value in db.execute(
                    "SELECT proof FROM budget_expirations WHERE team=? ORDER BY round,identity",
                    (team,),
                )
            ]
        return dict(
            schema="top40-v64-search-summary-v1",
            team=team,
            rounds=self.limits.rounds,
            round_history=history,
            history_sha256=digest(history),
            active_seconds=sum(row["active_seconds"] for row in history),
            tokens_used=used,
            tokens_reserved=reserved,
            known_tokens_lower_bound=used,
            maximum_unsettled_tokens=reserved,
            actual_total_tokens_known=not bool(reserved),
            unknown_usage=unknown,
            operationally_held_tokens=active_reserved,
            closed_unknown_request_ids=quarantined,
            category_ticket_counts=dict(kinds),
            status_counts=dict(statuses),
            distinct_evaluation_identities=len(identities),
            reserved_distinct_configurations=len(reserved_configurations),
            not_run_configuration_identities=sorted(reserved_configurations - identities),
            completed_evaluation_identities=len(completed),
            operational_replays=replays,
            incomplete_budget_attempts=expirations,
            unresolved=bool(active_reserved or statuses["begun"]),
            aggregate_token_ceiling=None,
            interpretation=(
                "Tickets are not independent trials. Unknown charges and original fault attempts "
                "remain retained."
            ),
        )

    def selection_info(self, team, number):
        return None

    def open_selection_checkpoint(self, *args, **kwargs):
        raise PermissionError(
            "V14 never reopens completed research through a legacy selection grant"
        )

    def quarantine_inference(self, *args, **kwargs):
        from .recovery import quarantine_inference

        return quarantine_inference(self, *args, **kwargs)

    def authorize_ticket_replay(self, team, number, identity, *, evidence):
        from .recovery import validate_fault_witness

        proof = validate_fault_witness(self, evidence, require_current_closure=True)
        if (proof["team"], proof["round"], proof["identity"]) != (team, number, identity):
            raise ValueError("original ticket recovery crosses a team, round or configuration")
        with self.transaction() as db:
            row = self._row(db, team, number)
            ticket = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if (
                row["running"] is not None
                or row["closed"]
                or row["main"] is not None
                or ticket is None
                or dict(ticket) != proof["original_ticket"]
                or ticket["status"] not in ("begun", "failed")
            ):
                raise BudgetExceeded("only the exact stopped unfinished original ticket can replay")
            if db.execute(
                "SELECT 1 FROM ticket_replays WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone():
                raise BudgetExceeded("one original operating fault permits at most one replay")
            db.execute(
                "INSERT INTO ticket_replays(team,round,identity,proof) VALUES(?,?,?,?)",
                (team, number, identity, canonical(evidence).decode()),
            )
            db.execute(
                "UPDATE tickets SET status='failed' WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            )
