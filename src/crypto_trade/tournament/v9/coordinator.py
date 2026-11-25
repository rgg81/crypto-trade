"""One bounded V9 research round within the available one or two organizer CPU slots."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue

from . import runtime
from .artifacts import atomic_json
from .clock import BudgetClock, SuspendMeter
from .control_audit import review_frozen_controls
from .cpu_budget import available_cpus
from .policy import POLICY, policy_sha256
from .readiness import status as readiness
from .verification import implementation_identity


def _budget_observation(handle, meter):
    """Queued output cannot keep charging time or credit suspension after process exit."""
    lock = getattr(handle, "_end_lock", None)
    with lock if lock is not None else contextlib.nullcontext():
        ended = getattr(handle, "ended", None)
        monotonic_end = getattr(handle, "ended_monotonic", None)
        now = time.time() if ended is None else ended
        observed_monotonic = time.monotonic() if ended is None else monotonic_end
    if observed_monotonic is None:
        raise ValueError("an observed process end requires its paired monotonic timestamp")
    tracker = handle.monitor.stall
    return (
        now,
        tracker.stalled_seconds + tracker.open_seconds(observed_monotonic),
        meter.reading_at(now, observed_monotonic),
    )


def _phase_prompt(role, held, resumed):
    """Describe actual outstanding work; no inference quota or strategy choice is imposed."""
    if role == "engineer":
        return (
            "Preserve any already-completed main and its exact source/configuration. "
            "Complete outstanding implementation and structural validation of the Researcher's "
            "declared mechanism and any remaining required baseline/main evaluations with "
            "precommitted artifacts and unchanged shared budgets. Once required work is complete, "
            "follow the supplied submission instructions. "
        )
    if role != "researcher":
        raise ValueError("unknown research phase role")
    if held["preregistered"]:
        return (
            "Continue your preregistered V9 work, preserving the declared fitting schedule "
            "and controls. "
        )
    if resumed:
        return (
            "Continue your existing V9 research draft and finish preregistration before "
            "feedback; retain completed notes rather than restarting. "
        )
    return "Begin independent V9 hypothesis research and preregistration. "


def _synchronize_clock_credit(ledger, team, clock, segment, *, policy=POLICY, seconds=3600):
    """Mirror accepted research-clock credit without reissuing any prior delta."""
    import math

    if (
        not isinstance(clock, BudgetClock)
        or clock.team != team
        or clock.round_id != "research"
        or clock.budget_seconds != seconds
        or clock.policy != policy
    ):
        raise ValueError("credit requires the team's current research clock")
    with clock._mutex:
        accepted = clock.open_segment
        if accepted is None:
            accepted = clock.segments[-1] if clock.segments else None
        if accepted is None or accepted.segment_id != segment:
            raise ValueError("credit requires the current or latest closed segment")
        total = accepted.credited_s
        if type(total) not in (float, int) or not math.isfinite(total) or total < 0:
            raise ValueError("invalid accepted clock credit")
        prefix = segment + ":clock-credit:"
        if hasattr(ledger, "clock_credit_snapshot"):
            owner, rows = ledger.clock_credit_snapshot(team, segment)
        else:
            with ledger.transaction() as db:
                owner = db.execute("SELECT * FROM teams WHERE team=?", (team,)).fetchone()
                rows = [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM incidents WHERE team=? ORDER BY rowid", (team,)
                    )
                    if r["id"] == segment or r["id"].startswith(segment + ":")
                ]
        amounts, previous_revision, previous_total = [], -1, 0.0
        for index, row in enumerate(rows):
            amount = row["credited_seconds"]
            if (
                type(amount) not in (float, int)
                or not math.isfinite(amount)
                or not 0 < amount <= seconds
            ):
                raise ValueError("invalid recorded segment credit")
            record = json.loads(row["reason"])
            amounts.append(amount)
            through = math.fsum(amounts)
            if (
                row["id"] != prefix + str(index)
                or not isinstance(record, dict)
                or set(record)
                != {"source", "segment", "clock_revision", "accepted_credit", "credited_through"}
                or record["source"] != "accepted_budget_clock"
                or record["segment"] != segment
                or type(record["clock_revision"]) is not int
                or record["clock_revision"] <= 0
                or not previous_revision <= record["clock_revision"] <= clock.revision
                or type(record["accepted_credit"]) not in (float, int)
                or not math.isfinite(record["accepted_credit"])
                or not previous_total <= record["accepted_credit"] <= total
                or record["accepted_credit"] < through
                or type(record["credited_through"]) not in (float, int)
                or not math.isfinite(record["credited_through"])
                or record["credited_through"] != through
                or record["clock_revision"] == previous_revision
                and record["accepted_credit"] != previous_total
            ):
                raise ValueError("recorded credit is not the exact accepted clock sequence")
            previous_revision, previous_total = record["clock_revision"], record["accepted_credit"]
        applied = math.fsum(amounts)
        if applied > total:
            raise ValueError("final clock credit is below already published credit")
        if total > applied and (
            owner is None
            or accepted.ended is None
            and owner["running"] != accepted.started
            or accepted.ended is not None
            and (owner["running"] is not None or owner["last_stopped"] != accepted.ended)
        ):
            raise ValueError("credit does not match the ledger's actual research segment")
        # A zero/no-op publication also preserves the ordinary voluntary-freeze path.
        while total > applied:
            amount = min(seconds, total - applied)
            through = math.fsum([*amounts, amount])
            if through > total:
                raise ValueError("credit delta exceeds the accepted clock total")
            ledger.credit_incident(
                team,
                prefix + str(len(amounts)),
                amount,
                json.dumps(
                    dict(
                        source="accepted_budget_clock",
                        segment=segment,
                        clock_revision=clock.revision,
                        accepted_credit=total,
                        credited_through=through,
                    ),
                    sort_keys=True,
                    allow_nan=False,
                ),
            )
            amounts.append(amount)
            applied = through
        return total


def _verified_frozen_local_close(service, team, handle, receipt, *, policy=POLICY, load_main=None):
    """Only a durable research_closed refusal after a verified immutable freeze finalizes."""
    import hashlib

    try:
        if (
            type(handle) is not runtime.SessionHandle
            or handle.poll() is None
            or handle.kill_failed
            or receipt.exit_code != handle.poll()
            or receipt.init_ok is not True
            or receipt.denials
            or receipt.init_failures
            or runtime.streams.model_violations(receipt, policy)
        ):
            return None
        with handle.relay._lock:
            refusal = handle.relay._last_admission_refusal
            prior_failures = frozenset(handle.relay._failed_requests)
        if prior_failures:
            return None
        if (
            type(refusal) is not dict
            or refusal.get("event") != "admission_refused"
            or refusal.get("reason") != "research_closed"
            or refusal.get("transport_classification") != "actual_provider_transport"
            or refusal.get("scope")
            != dict(thread_id=handle.rpc.thread_id, turn_id=handle.rpc.turn_id, compaction=False)
        ):
            return None
        held = service.ledger.status(team)
        if (
            not held["frozen"]
            or held["running"]
            or held["tokens_reserved_active"]
            or held["inference_overrun"]
        ):
            return None
        with service.ledger.transaction() as db:
            if (
                db.execute("SELECT id FROM requests WHERE id=?", (refusal["id"],)).fetchone()
                is not None
            ):
                return None
            chosen = (
                db.execute(
                    "SELECT kind,status,result FROM configurations WHERE team=? AND identity=?",
                    (team, held["main"]),
                ).fetchone()
                if load_main is None
                else None
            )
        if load_main is None:
            if (
                chosen is None
                or chosen["kind"] not in ("baseline", "main")
                or chosen["status"] != "complete"
            ):
                return None
            main = json.loads(chosen["result"])
            disk = json.loads((service.root / "results" / (held["main"] + ".json")).read_text())
            if disk != main:
                return None
        else:
            main = load_main(team, held["main"])
        if "configuration" not in main or not main.get("source_sha256"):
            return None
        return dict(
            reason="verified_frozen_after_research_closed",
            main=held["main"],
            refused_request_id=refusal["id"],
            refusal_sha256=hashlib.sha256(
                json.dumps(refusal, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            ).hexdigest(),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


class ResearchCoordinator:
    def __init__(
        self,
        service,
        *,
        toolchain,
        cli,
        venv,
        evidence_root,
        launch=runtime.launch,
        control_reviewer=review_frozen_controls,
    ):
        self.service = service
        self.toolchain, self.cli, self.venv = Path(toolchain), Path(cli), Path(venv)
        self.evidence_root = Path(evidence_root)
        self.launch = launch
        self.control_reviewer = control_reviewer
        self.policy, self.budget_seconds = POLICY, 3600
        self.maximum_attempts = 3

    def _admitted(self, team, handle, clock, now):
        pass

    def _clock_path(self, spec):
        return Path(spec.stage) / "clock-state.json"

    def _prompt(self, role, held, resumed):
        return _phase_prompt(role, held, resumed)

    def _credit(self, team, clock, segment):
        return _synchronize_clock_credit(self.service.ledger, team, clock, segment)

    def _frozen_close(self, team, handle, receipt):
        return _verified_frozen_local_close(self.service, team, handle, receipt)

    def _last_main(self, team):
        with self.service.ledger.transaction() as db:
            return db.execute(
                "SELECT identity FROM configurations WHERE team=? "
                "AND kind IN ('baseline','main') AND status='complete' "
                "ORDER BY rowid DESC LIMIT 1",
                (team,),
            ).fetchone()

    def _freeze(self, team, identity):
        return self.service.ledger.freeze(team, identity)

    def run(self, specs, *, decision):
        if self.service.synthetic:
            raise ValueError("synthetic service cannot activate real teams")
        if not readiness(self.evidence_root)["ready"]:
            raise ValueError("V9 live readiness gates remain incomplete")
        if (
            not isinstance(decision, dict)
            or decision.get("action") != "start_v9_research"
            or decision.get("policy") != policy_sha256()
            or decision.get("implementation") != implementation_identity()
            or not decision.get("user_words")
            or not decision.get("journal_receipt")
        ):
            raise PermissionError("a separately recorded activation decision is required")
        if set(specs) != set(POLICY.teams):
            raise ValueError("the frozen eight-team field is required")
        cpus = available_cpus()
        self.service.prepare_validation()
        slots = Queue()
        for cpu in cpus:
            slots.put(cpu)

        def task(team):
            cpu = slots.get()
            try:
                self.service.assign_cpu(team, cpu)
                return self.run_team(dataclasses.replace(specs[team], cpus=(cpu,)))
            finally:
                slots.put(cpu)

        with ThreadPoolExecutor(max_workers=len(cpus)) as pool:
            futures = {team: pool.submit(task, team) for team in POLICY.teams}
            return {team: future.result() for team, future in futures.items()}

    def run_team(self, spec, *, resource_epoch=None):
        """Infrastructure setup is complete before the research clock starts."""
        from .model_relay import RelayError

        team = spec.team
        state_path = self.service.root / "sessions" / (team + ".json")
        state = (
            json.loads(state_path.read_text())
            if state_path.exists()
            else dict(
                team=team,
                role="researcher",
                sessions={},
                resumed=[],
                attempts=0,
                status="prepared",
                message="",
            )
        )
        if resource_epoch is not None:
            binding = self.service.ledger.authorize_unknown_hold(
                resource_epoch, state=state, clock_path=Path(spec.stage) / "clock-state.json"
            )
            if (
                binding["previous_status"] != state["status"]
                or binding["authorized_status"] != "between_segments"
            ):
                raise ValueError("unapproved resource recovery state transition")
            state.setdefault("resource_epochs", []).append(binding)
            state["status"] = binding["authorized_status"]
            balances = self.service.ledger.status(team)
            unencumbered = max(
                0,
                self.policy.evidence.input_output_tokens
                - balances["tokens_used"]
                - balances["tokens_reserved"],
            )
            state["message"] += (
                " Organizer recovery notice: the previous native process and all transient Code "
                "Mode command/process/session/cell scopes were terminated and reaped. Their "
                "handles are invalid and must not be resumed. This does not certify any old "
                "work completed. Continue on this same attested native thread using only your "
                "own verified lane artifacts. Informational own shared tokens: "
                f"settled_used={balances['tokens_used']}; "
                f"held_unknown={balances['tokens_reserved']}; "
                f"unencumbered={unencumbered}. "
                f"Charged active seconds={balances['active_seconds']}; "
                f"at most {max(0, int(self.budget_seconds - balances['active_seconds']))} "
                "active seconds remain "
                "before further work. Original tickets, task and permissions remain."
            )
            # The old snapshot stays immutable; this is a NEW approved transition record.
            atomic_json(state_path, state)
        held = self.service.ledger.status(team)
        if held["tokens_reserved_active"] or held["inference_overrun"]:
            state["status"] = "usage_reconciliation_required"
            atomic_json(state_path, state)
            return state
        if state["status"] in ("inference_admission_refused", "provider_terminal_failure"):
            return state
        if held["running"] or state["status"] in (
            "running",
            "organizer_recovery_required",
            "recovery_required",
        ):
            # No process/time/usage reset on a coordinator crash. Reconcile the existing owned
            # scope and its attested receipts before running another segment.
            state["status"] = "recovery_required"
            atomic_json(state_path, state)
            return state
        clock = BudgetClock(
            self._clock_path(spec),
            team=team,
            round_id="research",
            budget_seconds=self.budget_seconds,
            policy=self.policy,
        )
        clock_root = next(
            bind.source for bind in spec.binds if bind.target == runtime.jail.JAIL_CLOCK
        )
        while (
            not held["frozen"]
            and clock.remaining(time.time()) > 0
            and state["attempts"] < self.maximum_attempts
        ):
            role = state["role"]
            session = state["sessions"].setdefault(role, runtime.new_session_id())
            segment = runtime.new_session_id()
            request = runtime.SessionRequest(
                team,
                segment,
                self._prompt(role, held, role in state["resumed"]) + state["message"],
                session,
                role in state["resumed"],
                role,
                "max",
            )
            meter = SuspendMeter(time.time, time.monotonic)
            started = time.time()
            self.service.ledger.start(team, started_at=started)
            clock.start_segment(segment, started)
            clock.write_public(clock_root / "budget.json", time.time())
            state["status"] = "running"
            atomic_json(state_path, state)
            handle = None
            transfer = None
            handoff_drain = None
            try:
                handle = self.launch(
                    request,
                    spec,
                    policy=self.policy,
                    cli=self.cli,
                    venv=self.venv,
                    toolchain=self.toolchain,
                    evaluation_service=self.service,
                    allow_non_main_thread=True,
                    stream_log=self.service.root / "session-logs" / (segment + ".jsonl"),
                )
                warned = set()
                terminal_failure = None
                for event in handle.events(heartbeat=0.25):
                    if event is not None and runtime.streams.event_kind(event) == "system/init":
                        actual = event.get("session_id")
                        if (
                            not isinstance(actual, str)
                            or str(uuid.UUID(actual)) != actual
                            or not handle.monitor.init_ok
                            or (request.resume and actual != session)
                        ):
                            raise ValueError("unattested or changed participant session identity")
                        state["sessions"][role] = actual
                        state["resumed"] = sorted(set(state["resumed"]) | {role})
                        atomic_json(state_path, state)
                    now, stall_seconds, suspend_seconds = _budget_observation(handle, meter)
                    clock.heartbeat(
                        now, stall_seconds=stall_seconds, suspend_seconds=suspend_seconds
                    )
                    self._credit(team, clock, segment)
                    clock.write_public(clock_root / "budget.json", now)
                    if getattr(getattr(handle, "monitor", None), "init_ok", False):
                        self._admitted(team, handle, clock, now)
                    if (
                        event is not None
                        and runtime.streams.event_kind(event) == "result"
                        and event.get("subtype")
                        in ("inference_admission_refused", "provider_terminal_failure")
                    ):
                        terminal_failure = event["subtype"]
                        handle.terminate(grace_s=2)
                        break
                    held = self.service.ledger.status(team)
                    if held["inference_overrun"]:
                        terminal_failure = "usage_reconciliation_required"
                        handle.terminate(grace_s=2)
                        break
                    remaining = clock.remaining(now)
                    for warning in (1800, 900, 300):
                        if remaining <= warning and warning not in warned:
                            handle.send_prompt(
                                f"Informational shared active time: at most {int(remaining)} "
                                "seconds remain. The governing task, original host deadline and "
                                "freeze/wait rules still apply. This notice does not request "
                                "freezing or terminating work. If already awaiting a Code Mode "
                                "cell, continue that SAME cell with functions.wait using "
                                "terminate=false, yield_time_ms=3600000 and the existing output "
                                "bound."
                            )
                            warned.add(warning)
                    transfer = self.service.ledger.take_handoff(team)
                    if (
                        event is not None
                        and runtime.streams.event_kind(event) == "result"
                        and event.get("subtype") == "role_handoff"
                    ):
                        context = handle.relay.research_context
                        if (
                            transfer is None
                            or context.team != team
                            or context.role != role
                            or transfer["seq"] <= context.handoff_seq
                        ):
                            raise ValueError(
                                "closed research actor has no matching durable handoff"
                            )
                    if transfer or held["frozen"] or remaining <= 0:
                        if transfer and getattr(handle, "relay", None) is not None:
                            try:
                                handoff_drain = handle.relay.prepare_handoff(transfer)
                            except RelayError:
                                if not handle.relay.closed.is_set():
                                    raise
                                handle.wait(timeout=5)
                                handoff_drain = handle.relay.acknowledge_closed_handoff(
                                    transfer, handle
                                )
                        if not handoff_drain or handoff_drain.get("mode") is None:
                            handle.interrupt()
                            handle.terminate(grace_s=2)
                        break
                handle.wait(timeout=5)
                receipt = handle.receipt()
                ended_monotonic = getattr(handle, "receipt_monotonic", None)
                suspend_seconds = (
                    meter.reading_at(receipt.ended, ended_monotonic)
                    if ended_monotonic is not None
                    else meter.reading()
                )
                closed_at = receipt.ended
                if handoff_drain is not None:
                    # The native actor/tools are already reaped. Only the host-owned billing
                    # stream remains; its wall time is charged without new stall/suspend credit.
                    while handoff_drain.get("mode") != "closed_empty_acknowledgement":
                        observed_at = time.time()
                        settlement = handle.relay.handoff_state()
                        if (
                            settlement["phase"] != "draining"
                            or observed_at >= handoff_drain["deadline"]
                        ):
                            break
                        clock.heartbeat(
                            observed_at,
                            stall_seconds=receipt.stall_seconds,
                            suspend_seconds=suspend_seconds,
                        )
                        self._credit(team, clock, segment)
                        clock.write_public(clock_root / "budget.json", observed_at)
                        handle.relay.wait_handoff(
                            min(0.25, handoff_drain["deadline"] - observed_at)
                        )
                    else:
                        settlement = dict(phase="settled")
                    if handoff_drain.get("mode") is None:
                        handle.relay.finish_handoff()
                    closed_at = time.time()
                    if closed_at < receipt.ended:
                        raise ValueError("host clock moved backwards during handoff settlement")
                    phase = (
                        "deadline"
                        if closed_at >= handoff_drain["deadline"]
                        else settlement["phase"]
                    )
                    binding = dict(
                        handoff_drain,
                        phase=phase,
                        target_role=transfer["role"],
                        segment=segment,
                        native_ended_at=receipt.ended,
                        closed_at=closed_at,
                    )
                    state.setdefault("handoff_settlements", []).append(binding)
                    handle.relay._record(dict(event="handoff_settlement", **binding))
                    if phase != "settled":
                        terminal_failure = "usage_reconciliation_required"
                clock.end_segment(
                    closed_at,
                    stall_seconds=receipt.stall_seconds,
                    suspend_seconds=suspend_seconds,
                )
                self.service.ledger.stop(team, ended_at=closed_at)
                self._credit(team, clock, segment)
                atomic_json(
                    self.service.root / "session-receipts" / (segment + ".json"),
                    dataclasses.asdict(receipt),
                )
                if terminal_failure is not None:
                    frozen_close = (
                        self._frozen_close(team, handle, receipt)
                        if terminal_failure == "inference_admission_refused"
                        else None
                    )
                    if frozen_close is not None:
                        state.setdefault("frozen_local_closes", []).append(frozen_close)
                        state["status"] = "between_segments"
                        atomic_json(state_path, state)
                        break  # Only leave research; canonical frozen checks run below.
                    state["status"] = terminal_failure
                    atomic_json(state_path, state)
                    return state
                if transfer:
                    state.update(role=transfer["role"], message=transfer["message"])
                elif receipt.exit_code == 0 and receipt.init_ok and not receipt.is_error:
                    # A completed model turn does not end the team's shared research hour.
                    # Resume the same attested role thread until it freezes or time expires.
                    state["message"] = (
                        "Continue within your remaining shared research hour. "
                        "A completed turn does not freeze your chosen main."
                    )
                else:
                    state["attempts"] += 1
                    # Transient provider faults (500/503/429) surface as error_result turns. Back
                    # off before resuming so a flaky gateway is retried, not charged as a fatal
                    # attempt against a fresh session.
                    time.sleep(min(60, 10 * state["attempts"]))
                state["status"] = "between_segments"
            except Exception as error:
                import traceback

                incident = self.service.root / "incidents" / (segment + ".json")
                atomic_json(
                    incident,
                    dict(
                        team=team,
                        segment=segment,
                        at=time.time(),
                        error_type=type(error).__name__,
                        message_sha256=hashlib.sha256(str(error).encode()).hexdigest(),
                        code_message=str(error)[:1000]
                        if type(error).__name__
                        in ("RelayError", "SessionLaunchError", "ClockError", "BudgetExceeded")
                        else None,
                        traceback=[
                            dict(file=Path(f.filename).name, line=f.lineno, function=f.name)
                            for f in traceback.extract_tb(error.__traceback__)
                        ],
                    ),
                )
                state["incident"] = dict(
                    path=str(incident), sha256=hashlib.sha256(incident.read_bytes()).hexdigest()
                )
                if handoff_drain is not None:
                    handle.relay.finish_handoff()
                if handle is not None:
                    handle.kill()
                    if handle.poll() is None or handle.kill_failed:
                        state["status"] = "organizer_recovery_required"
                        atomic_json(state_path, state)
                        return state
                if clock.open_segment is not None:
                    closed = clock.end_segment(
                        time.time(),
                        stall_seconds=clock.open_segment.stall_s,
                        suspend_seconds=clock.open_segment.suspend_s,
                    )
                    self.service.ledger.stop(team, ended_at=closed.ended)
                    self._credit(team, clock, segment)
                else:
                    self.service.ledger.stop(team)
                state["status"] = "organizer_recovery_required"
                atomic_json(state_path, state)
                return state
            finally:
                clock.write_public(clock_root / "budget.json", time.time())
            atomic_json(state_path, state)
            held = self.service.ledger.status(team)
            if held["tokens_reserved_active"] or held["inference_overrun"]:
                state["status"] = "usage_reconciliation_required"
                atomic_json(state_path, state)
                return state
        held = self.service.ledger.status(team)
        if not held["frozen"] and clock.remaining(time.time()) > 0:
            # A failed retry budget cannot silently turn an unfinished hour into a freeze.
            state["status"] = "retry_limit_reached"
            atomic_json(state_path, state)
            return state
        if not held["frozen"]:
            last = self._last_main(team)
            if last is None:
                state["status"] = "no_completed_main"
                atomic_json(state_path, state)
                return state
            self._freeze(team, last["identity"])
            held = self.service.ledger.status(team)
        state["status"] = "frozen_checks"
        atomic_json(state_path, state)
        try:
            return self._frozen_checks(team, held, state, state_path)
        except Exception:
            # Preserve the freeze and all paid/evaluated receipts for scoped recovery.
            # One team's interrupted post-freeze audit must not abort the other lanes.
            state["status"] = "organizer_recovery_required"
            atomic_json(state_path, state)
            return state

    def _frozen_checks(self, team, held, state, state_path):
        main_report = json.loads(
            (self.service.root / "results" / (held["main"] + ".json")).read_text()
        )
        if main_report.get("status") != "development_pass":
            result = self.service.freeze_and_check(team, held["main"])
            state.update(status="withdrawn_development", checks=result)
            atomic_json(state_path, state)
            return state
        audit = self.control_reviewer(self.service, team, held["main"])
        if not audit["result"]["approved"] or audit["result"]["findings"]:
            state["status"] = "withdrawn_control_audit"
            atomic_json(state_path, state)
            return state
        result = self.service.freeze_and_check(team, held["main"])
        state.update(status="finished", checks=result)
        atomic_json(state_path, state)
        return state
