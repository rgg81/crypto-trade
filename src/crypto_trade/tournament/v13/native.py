"""Sequential blind V13 native sessions on the retained clock and transport lifecycle.

The shared coordinator is used only for process/time/usage recovery. V13 owns preregistration,
all feedback, candidate admission and closure. No source or successful receipt is inherited.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import tempfile
import time
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import runtime
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.budgets import InferenceAdmissionRefused
from crypto_trade.tournament.v9.coordinator import ResearchCoordinator as Lifecycle
from crypto_trade.tournament.v9.coordinator import (
    _synchronize_clock_credit,
    _verified_frozen_local_close,
)
from crypto_trade.tournament.v9.host import TeamDispatcher
from crypto_trade.tournament.v9.ipc_mailbox import MailboxServer
from crypto_trade.tournament.v10.native_ledger import NativeLedger as SharedNativeLedger

from .evidence import _read, _write_once
from .paths import private_root
from .policy import engine_policy
from .qualification import verify_report
from .runtime import require_runtime

TERMINAL = {"finished", "stopped_no_submission", "no_completed_main"}
RESEARCH_SCOPES = {
    "team-01": (
        "Test a trend or risk-premium mechanism, including its adverse-state exposure "
        "and falsifiers."
    ),
    "team-02": (
        "Test cross-sectional relative value with an observable compensation mechanism "
        "and matched simple controls."
    ),
    "team-03": (
        "Test a funding premium, separating the financing claim from the hedge's intended "
        "risk effect."
    ),
    "team-04": (
        "Test conditional risk allocation with causal regime definitions and explicit "
        "failure states."
    ),
    "team-05": (
        "Test a liquidity or turnover premium using only authorized bar proxies; disclose "
        "what those proxies cannot identify."
    ),
    "team-06": (
        "Test mean reversion against adverse-selection risk and an appropriately risk-matched "
        "baseline."
    ),
    "team-07": (
        "Test an exposure-neutral cross-asset mechanism, including residual concentration "
        "and hedge failure."
    ),
    "team-08": (
        "Challenge a simple economic-premium baseline; retain complexity only when "
        "predeclared comparisons support it."
    ),
}


def role_prompt(role, policy):
    if role not in ("researcher", "engineer"):
        raise ValueError("unknown V13 participant role")
    return (
        f"You are the {role} in a blind deterministic strategy research programme. "
        f"Use {policy.agents.model} with explicit max reasoning. "
        "Read docs/GENERALIZATION.md, docs/API.md and docs/RULES.json in the supplied kit. "
        "Use only your own fresh lane, the kit and authorized training data. "
        "Do not seek host files, credentials, skills, memory, Git history, other teams "
        "or extra agents. "
        "Register falsifiable observable economic predictions before feedback. Implement every "
        "required causal training fold, risk-matched comparison, negative control, "
        "parameter variant and stress. Unsupported or incomplete essential evidence "
        "blocks submission regardless of Sharpe. "
        "Use t13 budget for original shared time, metered usage and tickets. There is no aggregate "
        "token admission ceiling. Reserve the mandatory diagnostics before exploration. "
        "Use t13 preregister and t13 evaluate with frozen comparator/robustness sources "
        "and a learning "
        "question. Freeze one complete eligible candidate with t13 freeze IDENTITY, or stop early "
        "with t13 stop REASON when the evidence does not support continuation. "
        "Zero qualifiers is valid. "
        "Use t13 handoff researcher|engineer MESSAGE for a host-mediated transfer "
        "of your own work. "
        "No model call or external data is allowed inside the deterministic trading strategy. "
    )


class NativeLedger(SharedNativeLedger):
    def __init__(self, service):
        self.service = service
        self.bounds = service.organizer.design["research_budget"]
        super().__init__(service.organizer.ledger, service.number)

    def preregister(self, team, specification):
        return self.service.organizer.preregister(team, self.number, specification)

    def _stopped(self, team):
        return (self.service.root / "stops" / (team + ".json")).is_file()

    def status(self, team):
        value = super().status(team)
        with self.transaction() as db:
            value["configurations_used"] = db.execute(
                "SELECT count(DISTINCT identity) FROM tickets WHERE team=?", (team,)
            ).fetchone()[0]
        registered = self.service.organizer.root / "preregistrations" / team / str(self.number)
        value["preregistered"] = registered.is_dir() and any(registered.glob("*.json"))
        if self._stopped(team):
            value["frozen"] = True
        return value

    def admit_inference(self, team, request_id, **options):
        if self._stopped(team):
            raise InferenceAdmissionRefused("research_closed", remaining_tokens=None)
        input_limit = self.bounds["request_input_token_bound"]
        output_limit = self.bounds["request_output_token_bound"]
        if input_limit is None or output_limit is None:
            raise InferenceAdmissionRefused("unqualified_request_bounds", remaining_tokens=None)
        if options["input_bound"] > input_limit or options["maximum_output"] > output_limit:
            raise InferenceAdmissionRefused("per_request_bound", remaining_tokens=None)
        prepare = options.get("prepare_input")
        if prepare is not None:

            def bounded(context):
                measured = prepare(context)
                if measured > input_limit:
                    raise InferenceAdmissionRefused("per_request_bound", remaining_tokens=None)
                return measured

            options["prepare_input"] = bounded
        return super().admit_inference(team, request_id, **options)


class Dispatcher(TeamDispatcher):
    def operation(self, message):
        service, team = self.service, self.team
        operation = message.get("operation")
        if operation == "budget" and set(message) == {"operation"}:
            return service.ledger.status(team)
        if operation == "preregister" and set(message) == {"operation", "registration"}:
            return service.organizer.preregister(team, service.number, message["registration"])
        if operation == "handoff" and set(message) == {"operation", "role", "message"}:
            service.ledger.handoff(team, message["role"], message["message"])
            return dict(queued=True)
        if operation == "stop" and set(message) == {"operation", "reason"}:
            reason = message["reason"]
            if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 4096:
                raise ValueError("a specific bounded stopping reason is required")
            service.organizer.ledger.check_active(team, service.number)
            _write_once(
                service.root,
                "stops/" + team + ".json",
                dict(
                    schema="top40-v13-voluntary-stop-v1",
                    team=team,
                    round=service.number,
                    reason=reason,
                    at=time.time(),
                    original_limits_preserved=True,
                ),
            )
            return dict(stop_requested=True, reason=reason)
        if operation == "freeze" and set(message) == {"operation", "identity"}:
            return service.organizer.freeze(team, service.number, message["identity"])
        if operation == "evaluate" and set(message) == {
            "operation",
            "source",
            "configuration",
            "registration",
            "comparators",
            "robustness",
            "question",
        }:
            question = message["question"]
            if not isinstance(question, str) or not 1 <= len(question.strip()) <= 4096:
                raise ValueError("every request must state what it will learn or falsify")
            comparators, variants = message["comparators"], message["robustness"]
            if not isinstance(comparators, dict) or not isinstance(variants, list):
                raise ValueError("exact comparator and parameter source bundles are required")
            with tempfile.TemporaryDirectory(prefix="v13-upload-", dir=service.root) as temporary:
                root = Path(temporary)

                def source_bundle(item, name):
                    if not isinstance(item, dict) or set(item) != {"source", "configuration"}:
                        raise ValueError("source and configuration are required")
                    source = item["source"]
                    if not isinstance(source, str) or not 0 < len(source.encode()) <= 262_144:
                        raise ValueError("source exceeds the reviewed envelope")
                    path = root / (name + ".py")
                    path.write_text(source)
                    return dict(source=path, configuration=item["configuration"])

                main = source_bundle(
                    {key: message[key] for key in ("source", "configuration")}, "main"
                )
                controls = {
                    key: source_bundle(value, "control-" + str(i))
                    for i, (key, value) in enumerate(comparators.items())
                }
                robustness = [
                    source_bundle(value, "variant-" + str(i)) for i, value in enumerate(variants)
                ]
                _write_once(
                    service.root,
                    "questions/" + team + "/" + digest(message) + ".json",
                    dict(question=question, request=digest(message), at=time.time()),
                )
                result = service.organizer.evaluate(
                    team,
                    service.number,
                    main["source"],
                    main["configuration"],
                    message["registration"],
                    comparators=controls,
                    robustness=robustness,
                )
            numerical = verify_report(
                service.organizer.numerical_report_path(team, result["identity"]),
                binding=result["binding"],
            )
            # Private artifact paths and host registry details never enter participant feedback.
            feedback = {
                key: result[key]
                for key in (
                    "identity",
                    "numerical_status",
                    "eligible_for_outer",
                    "robustness",
                    "performance_evidence",
                )
            }
            feedback.update(
                mechanism={
                    key: result["mechanism"][key]
                    for key in ("eligibility", "comparisons", "components", "reviews")
                },
                scenarios=numerical["scenarios"],
                stresses={
                    key: {name: value[name] for name in ("status", "checks", "evidence_kind")}
                    for key, value in numerical["stresses"].items()
                },
            )
            return feedback
        raise ValueError("unknown V13 participant operation")


class RoundService:
    def __init__(self, organizer, number):
        self.organizer, self.number = organizer, number
        self.root = private_root(
            organizer.root / "native-rounds" / str(number), synthetic=organizer.synthetic
        )
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.synthetic = organizer.synthetic
        self.worker = organizer.worker
        self.ledger = NativeLedger(self)

    def mailbox(self, endpoint, team):
        if endpoint.namespace != "t13":
            raise ValueError("V13 research requires its own host mailbox")
        return MailboxServer(endpoint, self, team, dispatcher=Dispatcher)


@dataclasses.dataclass(frozen=True)
class Activation:
    release: Path
    authorization: Path
    policy: object
    number: int

    def verify(self, service, spec):
        from .release import require_admission
        from .workspace import verify_stage

        if type(service) is not RoundService or service.synthetic or self.number != service.number:
            raise PermissionError(
                "V13 native activation requires the actual authorized research round"
            )
        if service.organizer.release != self.release or self.policy != engine_policy(
            service.organizer.design, team=spec.team
        ):
            raise PermissionError("V13 native policy or prepared release changed")
        result = require_admission(
            self.release, self.authorization, team=spec.team, binding=service.organizer.context
        )
        verify_stage(spec, design=service.organizer.design, number=service.number)
        return result


class ResearchCoordinator(Lifecycle):
    def __init__(self, service, *, activation, toolchain, cli, venv, evidence_root):
        super().__init__(
            service,
            toolchain=toolchain,
            cli=cli,
            venv=venv,
            evidence_root=evidence_root,
            launch=self._launch,
        )
        self.activation = activation
        self.policy = activation.policy
        self.budget_seconds = service.ledger.limits.round_seconds
        self.maximum_attempts = 2

    def _launch(self, request, spec, **options):
        self.activation.verify(self.service, spec)
        return runtime.launch(request, spec, **options, v13_activation=self.activation)

    def _clock_path(self, spec):
        return (
            self.service.organizer.root
            / "native-clocks"
            / str(self.service.number)
            / (spec.team + ".json")
        )

    def _prompt(self, role, held, resumed):
        return (
            role_prompt(role, self.policy)
            + (
                "Continue only your own attested thread and saved lane work. "
                if resumed
                else "Begin with fresh independent source. "
            )
            + "Your assigned economic question: "
            + RESEARCH_SCOPES[self.team]
        )

    def _credit(self, team, clock, segment):
        return _synchronize_clock_credit(
            self.service.ledger,
            team,
            clock,
            segment,
            policy=self.policy,
            seconds=self.budget_seconds,
        )

    def _admitted(self, team, handle, clock, now):
        path = (
            self.service.organizer.root
            / "provider-admissions"
            / team
            / (str(self.service.number) + ".json")
        )
        if path.exists():
            return
        with handle.relay._lock:
            provider = handle.relay.provider_admission
        if (
            not provider
            or provider.get("transport_classification") != "actual_provider_transport"
            or provider.get("thread_id") != handle.rpc.thread_id
            or handle.poll() is not None
            or provider.get("at", now + 1) > now
            or clock.remaining(now) <= 0
        ):
            return
        with self.service.ledger.transaction() as db:
            request = db.execute(
                "SELECT id FROM requests WHERE id=? AND team=? AND round=?",
                (provider["request_id"], team, self.service.number),
            ).fetchone()
        if request is None:
            raise ValueError("actual provider admission lacks its original resource reservation")
        prepared, _ = _read(
            self.service.organizer.root, f"admissions/{team}/{self.service.number}.json"
        )
        requested, _ = _read(
            self.service.organizer.root, f"admissions/{team}/{self.service.number}-request.json"
        )
        body = dict(
            schema="top40-v13-provider-admission-v1",
            binding=self.service.organizer.context,
            team=team,
            round=self.service.number,
            session=handle.rpc.thread_id,
            provider=provider,
            first_request_observed_at=requested["first_request_observed_at"],
            exact_user_request_at=None,
            readiness_admitted_at=prepared["admitted_at"],
            provider_admitted_at=provider["at"],
            clock_remaining_seconds=clock.remaining(now),
            original_clock_preserved=True,
        )
        _write_once(
            self.service.organizer.root, str(path.relative_to(self.service.organizer.root)), body
        )
        print(json.dumps(body, allow_nan=False), flush=True)

    def _last_main(self, team):
        """Retain completed development evidence at the natural deadline, without another turn."""
        from .sealed import _selection_score

        if (self.service.root / "stops" / (team + ".json")).exists():
            return None
        organizer = self.service.organizer
        with organizer.ledger.transaction() as db:
            rows = db.execute(
                "SELECT identity FROM assessments WHERE team=? AND round=? ORDER BY identity",
                (team, self.service.number),
            ).fetchall()
        qualified = []
        for row in rows:
            identity = row["identity"]
            assessment, actual = _read(
                organizer.root, f"assessments/{team}/{self.service.number}/{identity}.json"
            )
            if actual != organizer.ledger.assessment_identity(team, self.service.number, identity):
                raise ValueError("a deadline checkpoint changed after organizer publication")
            if not assessment["eligible_for_outer"]:
                continue
            main = self._main(team, identity)
            numerical = verify_report(
                organizer.numerical_report_path(team, identity),
                binding=main["assessment"]["binding"],
            )
            if numerical["phase"] != "development" or numerical["numerical_status"] != "passed":
                raise ValueError("deadline retention requires complete development-only evidence")
            lower, drawdown = _selection_score(numerical)
            qualified.append(dict(identity=identity, sharpe_lower_bound=lower, drawdown=drawdown))
        if not qualified:
            return None
        selected = min(
            qualified,
            key=lambda row: (-row["sharpe_lower_bound"], row["drawdown"], row["identity"]),
        )
        relative = f"deadline-selections/{team}/{self.service.number}.json"
        selection = dict(
            schema="top40-v13-natural-deadline-selection-v1",
            binding=organizer.context,
            team=team,
            round=self.service.number,
            criterion="maximum_worst_cost_development_sharpe_lower_bound_then_drawdown_then_id",
            qualified=qualified,
            selected=selected["identity"],
            adaptive_research_extended=False,
            reserved_performance_opened=False,
        )
        if (organizer.root / relative).exists():
            if _read(organizer.root, relative)[0] != selection:
                raise ValueError("the original deadline selection cannot be replaced")
        else:
            _write_once(organizer.root, relative, selection)
        return dict(identity=selected["identity"])

    def _freeze(self, team, identity):
        return self.service.organizer.freeze(team, self.service.number, identity)

    def _main(self, team, identity):
        organizer = self.service.organizer
        report, actual = _read(
            organizer.root, f"assessments/{team}/{self.service.number}/{identity}.json"
        )
        if (
            actual != organizer.ledger.assessment_identity(team, self.service.number, identity)
            or not report["eligible_for_outer"]
        ):
            raise ValueError("a complete immutable V13 assessment is required")
        organizer._verify_assessment(report)
        report_path = organizer.numerical_report_path(team, identity)
        path = report_path.parent
        binding = report["binding"]
        numerical = verify_report(report_path, binding=binding)
        bundle, _ = _read(path / "bundles", numerical["bundle"] + ".json")
        return dict(
            configuration=bundle["configuration"],
            source_sha256=binding["source"],
            assessment=report,
        )

    def _frozen_close(self, team, handle, receipt):
        stopped = self.service.root / "stops" / (team + ".json")
        if stopped.exists() and type(handle) is runtime.SessionHandle:
            held = self.service.ledger.status(team)
            with handle.relay._lock:
                refusal = handle.relay._last_admission_refusal
                failed = bool(handle.relay._failed_requests)
            if (
                handle.poll() is not None
                and not handle.kill_failed
                and receipt.init_ok
                and not receipt.denials
                and not receipt.init_failures
                and not runtime.streams.model_violations(receipt, self.policy)
                and not held["running"]
                and not held["tokens_reserved_active"]
                and not held["inference_overrun"]
                and not failed
                and isinstance(refusal, dict)
                and refusal.get("reason") == "research_closed"
                and refusal.get("transport_classification") == "actual_provider_transport"
                and refusal.get("scope")
                == dict(
                    thread_id=handle.rpc.thread_id, turn_id=handle.rpc.turn_id, compaction=False
                )
            ):
                stop, _ = _read(self.service.root, "stops/" + team + ".json")
                return dict(
                    reason="verified_voluntary_stop", stop=digest(stop), refusal=digest(refusal)
                )
        return _verified_frozen_local_close(
            self.service, team, handle, receipt, policy=self.policy, load_main=self._main
        )

    def run_team(self, spec, *, resource_epoch=None):
        from .recovery import validate_host_grant

        if resource_epoch is not None:
            raise ValueError("V13 operational recovery requires its canonical original host grant")
        self.team = spec.team
        state_path = self.service.root / "sessions" / (spec.team + ".json")
        previous = _read(state_path.parent, state_path.name)[0] if state_path.exists() else {}
        self.maximum_attempts = 2 + validate_host_grant(
            self.service.organizer, spec.team, self.service.number, previous
        )
        state = super().run_team(spec)
        if state["status"] == "no_completed_main":
            self.service.organizer.ledger.close_round(spec.team, self.service.number)
            state["stopping_reason"] = "deadline_without_completed_qualified_candidate"
            atomic_json(self.service.root / "sessions" / (spec.team + ".json"), state)
        return state

    def _frozen_checks(self, team, held, state, state_path):
        if held["main"] is None:
            stopped, _ = _read(self.service.root, "stops/" + team + ".json")
            state.update(status="stopped_no_submission", stopping_reason=stopped["reason"])
        else:
            main = self._main(team, held["main"])
            state.update(
                status="finished",
                checks=dict(
                    eligible_for_outer=True,
                    assessment=digest(main["assessment"]),
                    statistical_eligibility=False,
                    launch_authority=False,
                ),
            )
        self.service.organizer.ledger.close_round(team, self.service.number)
        atomic_json(state_path, state)
        return state

    def run(self, specs, *, decision):
        require_runtime()
        if type(decision) is not Activation or decision != self.activation or not specs:
            raise PermissionError("an explicit qualified V13 activation is required")
        results = {}
        for team, spec in specs.items():
            if team != spec.team:
                raise ValueError("team stage identities differ")
            decision.verify(self.service, spec)
            self.service.organizer.admit(
                team, self.service.number, authorization=decision.authorization, start_clock=False
            )
            results[team] = self.run_team(spec)
            if results[team]["status"] not in TERMINAL:
                break
        return results


def qualify_provider(release, *, team, authorization):
    from .native_qualification import qualify_provider as execute

    return execute(release, team=team, authorization=authorization)


def _specification(value):
    fields = dict(value)
    fields["stage"], fields["stage_root"] = Path(fields["stage"]), Path(fields["stage_root"])
    fields["cpus"] = tuple(fields["cpus"])
    fields["binds"] = tuple(
        runtime.jail.Bind(**(item | dict(source=Path(item["source"])))) for item in fields["binds"]
    )
    return runtime.jail.JailSpec(**fields)


def run_research(release_path, authorization, *, team=None, number=1, all_rounds=False):
    """Run only the currently authorized and qualified selected teams, one at a time."""
    require_runtime()
    from crypto_trade.tournament.v9.snapshot import build_is_mount

    from .export import verify_kit
    from .release import _authority, artifact, load_release, require_admission
    from .service import OrganizerService
    from .workspace import prepare_stage, verify_stage

    release_path, authorization = Path(release_path), Path(authorization)
    release = load_release(release_path)
    request = _authority(authorization, release, "start_v13_research")
    teams = (
        (team,)
        if team
        else tuple(
            item["team"]
            for item in release.design["roster"]["assignments"]
            if item["team"] in request.get("teams", [])
        )
    )
    if not teams or len(set(teams)) != len(teams):
        raise ValueError("select an explicit nonempty authorized V13 team scope")
    if type(number) is not int or not 1 <= number <= release.design["research_budget"]["rounds"]:
        raise ValueError("unknown authorized V13 research round")
    for selected in teams:
        require_admission(release_path, authorization, team=selected, binding=release.binding)
    if all_rounds:
        completed = {}
        for selected in teams:
            completed[selected] = {}
            for current in range(number, release.design["research_budget"]["rounds"] + 1):
                result = run_research(release_path, authorization, team=selected, number=current)
                completed[selected][str(current)] = result[selected]
                if result[selected]["status"] not in TERMINAL:
                    return dict(
                        status="recovery_required", teams=completed, original_limits_preserved=True
                    )
        return dict(
            status="research_rounds_complete", teams=completed, field_independence_certified=False
        )
    stage_root = Path.home() / ".top40v13-stage"
    pin = artifact(release.artifacts["toolchain"], synthetic=False)
    if pin != stage_root / "toolchain.json":
        raise ValueError("research requires the exact V13-owned native toolchain")
    record = json.loads(pin.read_text())
    kit_source = artifact(release.artifacts["kit"], synthetic=False).parent
    kit_identity = verify_kit(kit_source, design=release.design)
    kit = stage_root / "kits" / kit_identity
    if not kit.exists():
        shutil.copytree(kit_source, kit, copy_function=shutil.copyfile)
    if verify_kit(kit, design=release.design) != kit_identity:
        raise ValueError("the native kit differs from the reviewed V13 export")
    training_root = stage_root / "training"
    training_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    identity = build_is_mount(
        release.store.root,
        training_root,
        cut=pd.Timestamp(release.design["calendar"]["training"]["end"]),
    )
    training = training_root / ("is-" + identity)
    organizer = OrganizerService(
        design=release.design,
        store=release.store,
        worker=release.worker,
        root=release.root,
        classification="actual_executed",
        policy=release.policy,
        release=release_path,
    )
    service = RoundService(organizer, number)
    map_path = release.root / "native-stages" / (str(number) + ".json")
    mapping = (
        json.loads(map_path.read_text())
        if map_path.exists()
        else dict(
            schema="top40-v13-native-stage-map-v1",
            release=release.identity,
            round=number,
            stages={},
        )
    )
    if mapping["release"] != release.identity or mapping["round"] != number:
        raise ValueError("the original native stage map belongs to another release or round")
    result = {}
    for selected in teams:
        if selected in mapping["stages"]:
            spec = _specification(mapping["stages"][selected])
            verify_stage(spec, design=release.design, number=number)
        else:
            spec = prepare_stage(
                selected,
                design=release.design,
                stage_root=stage_root,
                kit=kit,
                training=training,
                number=number,
            )
            if number > 1:
                prior_map = json.loads(
                    (release.root / "native-stages" / (str(number - 1) + ".json")).read_text()
                )
                previous = _specification(prior_map["stages"][selected])
                verify_stage(previous, design=release.design, number=number - 1)
                if previous.team != selected:
                    raise ValueError("previous-round work belongs to another participant")
                shutil.copytree(
                    previous.stage / "lane",
                    spec.stage / "lane/previous-round",
                    symlinks=True,
                    ignore=shutil.ignore_patterns(".t13-host"),
                )
            mapping["stages"][selected] = json.loads(
                json.dumps(dataclasses.asdict(spec), default=str)
            )
            atomic_json(map_path, mapping)
        policy = engine_policy(release.design, team=selected)
        activation = Activation(release_path, authorization, policy, number)
        coordinator = ResearchCoordinator(
            service,
            activation=activation,
            toolchain=pin,
            cli=Path(record["cli"]["path"]),
            venv=stage_root / "venv",
            evidence_root=release.root / "qualified",
        )
        result.update(coordinator.run({selected: spec}, decision=activation))
        if result[selected]["status"] not in TERMINAL:
            break
    return result
