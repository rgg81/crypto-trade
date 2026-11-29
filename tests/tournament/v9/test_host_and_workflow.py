import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.partitions import WindowPlan
from crypto_trade.tournament.v9.platform import EvaluationService, validate_configuration
from crypto_trade.tournament.v9.policy import policy_sha256
from crypto_trade.tournament.v9.qualification import Qualification
from crypto_trade.tournament.v9.verification import implementation_identity
from crypto_trade.tournament.v9.workflow import Tournament


def service(tmp_path, monkeypatch):
    import crypto_trade.tournament.v9.platform as module

    monkeypatch.setattr(module, "verify_generation", lambda *a, **kw: {})
    store = SimpleNamespace(id="synthetic-generation", kind="generation", root=tmp_path / "data")
    worker = WorkerSpec(Path.cwd() / ".venv/bin/python", tmp_path / "kit", "plain", cpus=(18,))
    result = EvaluationService(
        tmp_path / "host",
        store=store,
        windows=WindowPlan("2026-10-26T00:00:00Z"),
        worker=worker,
        runtime_identity="synthetic-runtime",
        synthetic=True,
    )
    rules = dict(
        hypothesis="synthetic",
        falsifier="synthetic",
        robustness=[
            dict(parameter=name, relative=relative)
            for name in ("horizon", "span")
            for relative in (-0.2, 0.2)
        ],
        ablations=[dict(parameter=name, value=0) for name in ("componentA", "componentB")],
    )
    result.ledger.preregister("team-01", rules)
    result.ledger.approve_preregistration("team-01", "synthetic review")
    result.ledger.start("team-01")
    calls = []

    def run(team, path, configuration, identity):
        calls.append(path.read_bytes())
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        q = Qualification(team, sha, "development_pass", (), 1.0, 0.1, 0.1, 1.0)
        return dict(
            identity=identity,
            configuration=configuration,
            source_sha256=sha,
            qualification=q.as_dict(),
            status=q.status,
            scenarios={},
        )

    monkeypatch.setattr(result, "_run", run)
    return result, rules, calls


def test_frozen_checks_are_identity_bound_and_run_once(tmp_path, monkeypatch):
    import crypto_trade.tournament.v9.platform as module

    host, rules, calls = service(tmp_path, monkeypatch)
    source = tmp_path / "strategy.py"
    source.write_text("def build_strategy(configuration):\n    return None\n")
    configuration = dict(horizon=100, span=100, componentA=1, componentB=1)
    main = host.evaluate("team-01", source, configuration)
    host.freeze("team-01", main["identity"])
    with pytest.raises(BudgetExceeded):
        host.freeze_and_check("team-01", main["identity"])
    audit = dict(
        binding=dict(
            main=main["identity"],
            source=main["source_sha256"],
            configuration=digest(configuration),
            preregistration=digest(rules),
            policy=policy_sha256(),
            implementation=host.implementation,
        ),
        result=dict(approved=True, findings=[]),
    )
    atomic_json(host.root / "control-audits/team-01.json", audit)
    checks = []

    def verify(path, store, **kwargs):
        checks.append(kwargs["cost_multiplier"])
        return dict(
            passed=True,
            configuration=configuration,
            implementation=host.implementation,
            data=store.id,
            runtime=host.runtime_identity,
            cost_multiplier=kwargs["cost_multiplier"],
            readiness_evidence=False,
        )

    monkeypatch.setattr(module, "verify_strategy", verify)
    first = host.freeze_and_check("team-01", main["identity"])
    second = host.freeze_and_check("team-01", main["identity"])
    assert first == second and first["robustness_passed"]
    assert checks == [1.0, 2.0]
    assert len(calls) == 7
    assert host.ledger.status("team-01")["configurations"] == dict(main=1, robustness=4, ablation=2)


def test_source_mutation_after_snapshot_cannot_poison_cache(tmp_path, monkeypatch):
    import crypto_trade.tournament.v9.platform as module

    host, _, calls = service(tmp_path, monkeypatch)
    source = tmp_path / "strategy.py"
    original = "def build_strategy():\n    return None\n"
    source.write_text(original)
    actual = module.snapshot_bundle

    def changed(path, *args, **kwargs):
        result = actual(path, *args, **kwargs)
        path.write_text("raise RuntimeError\n")
        return result

    monkeypatch.setattr(module, "snapshot_bundle", changed)
    first = host.evaluate("team-01", source, {})
    source.write_text(original)
    second = host.evaluate("team-01", source, {})
    assert first == second and calls == [original.encode()]


@pytest.mark.parametrize(
    "configuration",
    [{"history": [0] * 9}, {"date": "2026-01-01"}, {"data": float("nan")}, {"blob": "X" * 40}],
)
def test_configuration_cannot_embed_data_payloads(configuration):
    with pytest.raises(ValueError):
        validate_configuration(configuration)


def synthetic_workflow(tmp_path):
    windows = WindowPlan("2026-10-26T00:00:00Z")
    host = SimpleNamespace(
        root=tmp_path,
        windows=windows,
        store=SimpleNamespace(id="generation", kind="generation"),
        runtime_identity="runtime",
        synthetic=True,
        provenance_verified=False,
    )
    workflow = Tournament(host)
    source = b"def build_strategy():\n    return None\n"
    sha = hashlib.sha256(source).hexdigest()
    frozen = dict(source_sha256=sha, configuration={})
    bundle = digest(dict(source=sha, configuration={}))
    target = tmp_path / "bundles" / bundle / "strategy.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(source)
    field = dict(
        schema="top40-v9-frozen-field-v1",
        entries=[dict(team="team-01", frozen=frozen, family="F01")],
        frozen_finalists=1,
        policy=policy_sha256(),
        implementation=implementation_identity(),
        windows=windows.sha256,
        data=host.store.id,
        runtime=host.runtime_identity,
        frozen_at="2026-10-26T08:00:00Z",
        prospective_start="2026-11-02T00:00:00Z",
        prospective_end="2027-11-01T00:00:00Z",
        classification="synthetic",
    )
    field["identity"] = digest(field)
    atomic_json(workflow.root / "field.json", field)
    atomic_json(workflow.root / "release.json", dict(selected=["team-01"]))
    decision = dict(
        action="continue_frozen_observation",
        field=field["identity"],
        user_words="synthetic fixture",
        journal_receipt="synthetic fixture",
    )
    return workflow, decision


def test_live_gap_week_requires_a_real_publication(tmp_path):
    workflow, decision = synthetic_workflow(tmp_path)
    with pytest.raises(ValueError, match="every prospective Monday"):
        workflow.continue_frozen(
            "team-01", end="2026-10-27T00:00:00Z", decision=decision, publication_times={}
        )


def test_changed_windows_cannot_reuse_frozen_field(tmp_path):
    workflow, decision = synthetic_workflow(tmp_path)
    workflow.service.windows = WindowPlan("2026-11-02T00:00:00Z")
    with pytest.raises(ValueError, match="frozen window"):
        workflow.continue_frozen(
            "team-01", end="2026-11-03T00:00:00Z", decision=decision, publication_times={}
        )


@pytest.mark.parametrize("preregistered,resumed", [(False, False), (False, True), (True, True)])
def test_coordinator_observes_stalls_and_parks_no_completed_main(
    tmp_path, monkeypatch, preregistered, resumed
):
    import time

    from crypto_trade.tournament.v9 import coordinator, runtime, streams
    from crypto_trade.tournament.v9.coordinator import ResearchCoordinator

    host, _, _ = service(tmp_path, monkeypatch)
    host.ledger.stop("team-01")
    if not preregistered:
        with host.ledger.transaction() as db:
            db.execute("UPDATE teams SET prereg=NULL WHERE team='team-01'")
            db.execute("DELETE FROM approvals WHERE team='team-01'")
    now = SimpleNamespace(value=time.time())
    host.ledger.now = lambda: now.value
    monkeypatch.setattr(
        coordinator, "time", SimpleNamespace(time=lambda: now.value, monotonic=lambda: now.value, sleep=lambda s: None)
    )
    stage = tmp_path / "stage"
    clock = stage / "public-clock"
    clock.mkdir(parents=True)
    spec = SimpleNamespace(
        team="team-01",
        stage=stage,
        binds=[SimpleNamespace(target=runtime.jail.JAIL_CLOCK, source=clock)],
    )

    class Handle:
        monitor = SimpleNamespace(init_ok=True, stall=streams.StallTracker())

        def events(self, **kwargs):
            yield dict(type="system", subtype="init", session_id=actual)
            now.value += 3600
            yield None

        def stall_seconds(self):
            return 0.0

        def wait(self, **kwargs):
            return 0

        def receipt(self):
            return streams.SessionReceipt(0, "success", began, now.value, 0.0, (), (), 0.0, True)

        def send_prompt(self, message):
            pass

        def interrupt(self):
            pass

        def terminate(self, **kwargs):
            pass

        def kill(self):
            raise AssertionError("a successful scripted segment should not be killed")

    began = now.value
    actual = runtime.new_session_id()
    requests = []
    if resumed:
        atomic_json(
            host.root / "sessions/team-01.json",
            dict(
                team="team-01",
                role="researcher",
                sessions={"researcher": actual},
                resumed=["researcher"],
                attempts=0,
                status="between_segments",
                message="existing draft",
            ),
        )

    def launch(request, *args, **kwargs):
        requests.append(request)
        return Handle()

    runner = ResearchCoordinator(
        host,
        toolchain=tmp_path / "pin",
        cli=tmp_path / "cli",
        venv=tmp_path / "venv",
        evidence_root=tmp_path / "evidence",
        launch=launch,
    )
    result = runner.run_team(spec)
    assert requests[0].resume is resumed
    if preregistered:
        assert requests[0].prompt.startswith("Continue your preregistered V9 work")
    elif resumed:
        assert requests[0].prompt.startswith("Continue your existing V9 research draft")
    else:
        assert requests[0].prompt.startswith("Begin independent V9 hypothesis research")
        assert "registered" not in requests[0].prompt
    assert result["status"] == "no_completed_main"
    assert result["sessions"]["researcher"] == actual
    assert not host.ledger.status("team-01")["running"]
    assert len(list((host.root / "session-receipts").glob("*.json"))) == 1


@pytest.mark.parametrize(
    "mode",
    [
        "continue",
        "handoff",
        "closed-handoff",
        "orphan-role-close",
        "freeze",
        "failures",
        "startup-failures",
        "admission-refused",
        "provider-failure",
        "processing-overhead",
        "delayed-consumption",
    ],
)
def test_coordinator_retains_hour_threads_and_budgets_across_finished_turns(
    tmp_path, monkeypatch, mode
):
    import threading
    import time

    from crypto_trade.tournament.v9 import coordinator, runtime, streams

    host, _, _ = service(tmp_path, monkeypatch)
    host.ledger.stop("team-01")
    now = SimpleNamespace(value=time.time())
    now.monotonic = now.value
    host.ledger.now = lambda: now.value
    monkeypatch.setattr(
        coordinator,
        "time",
        SimpleNamespace(
            time=lambda: now.value,
            monotonic=lambda: now.monotonic if mode == "delayed-consumption" else now.value,
            sleep=lambda s: None,
        ),
    )
    with host.ledger.transaction() as db:
        db.execute("UPDATE teams SET seconds=0 WHERE team='team-01'")
    host.ledger.start("team-01")
    source = tmp_path / "strategy.py"
    source.write_text("def build_strategy(configuration):\n    return None\n")
    main = host.evaluate("team-01", source, {})
    if mode == "startup-failures":
        host.ledger.reserve_inference(
            "team-01", "earlier-confirmed-usage", input_bound=20, maximum_output=20
        )
        host.ledger.reconcile_inference("earlier-confirmed-usage", input_tokens=7, output_tokens=4)
    host.ledger.stop("team-01")
    if mode == "processing-overhead":
        original_start, original_stop = host.ledger.start, host.ledger.stop

        def delayed_start(team, *, started_at=None):
            assert started_at == now.value
            now.value += 5
            return original_start(team, started_at=started_at)

        def delayed_stop(team, *, ended_at=None):
            assert ended_at == now.value
            now.value += 7
            return original_stop(team, ended_at=ended_at)

        monkeypatch.setattr(host.ledger, "start", delayed_start)
        monkeypatch.setattr(host.ledger, "stop", delayed_stop)
    stage = tmp_path / "stage"
    public = stage / "clock"
    public.mkdir(parents=True)
    spec = SimpleNamespace(
        team="team-01",
        stage=stage,
        binds=[SimpleNamespace(target=runtime.jail.JAIL_CLOCK, source=public)],
    )
    requests = []
    sessions = {role: runtime.new_session_id() for role in ("researcher", "engineer")}

    class Handle:
        def __init__(self, request):
            self.request, self.began = request, now.value
            self.relay = SimpleNamespace(
                research_context=host.ledger.inference_context("team-01", request.role),
                # This scripted fixture has no active provider handlers to drain.
                prepare_handoff=lambda transfer: None,
            )
            self.monitor = SimpleNamespace(
                init_ok=mode != "startup-failures", stall=streams.StallTracker()
            )
            self.ended = self.ended_monotonic = self.receipt_monotonic = None
            self.kill_failed = False
            self._end_lock = threading.Lock()

        def events(self, **kwargs):
            if mode != "startup-failures":
                yield dict(type="system", subtype="init", session_id=sessions[self.request.role])
                host.ledger.reserve_inference(
                    "team-01", self.request.segment_id, input_bound=10, maximum_output=10
                )
                host.ledger.reconcile_inference(
                    self.request.segment_id, input_tokens=2, output_tokens=3
                )
            if mode in ("handoff", "closed-handoff") and len(requests) == 1:
                host.ledger.handoff("team-01", "engineer", "Continue implementation")
            if mode in ("processing-overhead", "delayed-consumption"):
                now.value += min(1200, 3600 - host.ledger.status("team-01")["active_seconds"])
            else:
                now.value += (
                    10
                    if mode
                    in ("failures", "startup-failures", "admission-refused", "provider-failure")
                    else 1200
                )
            if mode in ("admission-refused", "provider-failure"):
                yield dict(
                    type="result",
                    subtype="inference_admission_refused"
                    if mode == "admission-refused"
                    else "provider_terminal_failure",
                    is_error=True,
                )
                return
            if mode in ("closed-handoff", "orphan-role-close") and len(requests) == 1:
                yield dict(type="result", subtype="role_handoff", is_error=False)
                return
            if mode == "freeze":
                host.ledger.freeze("team-01", main["identity"])
            if mode == "delayed-consumption":
                now.monotonic += now.value - self.began
                self.ended, self.ended_monotonic = now.value, now.monotonic
                now.value += 17
                now.monotonic += 3  # Fourteen seconds of suspension happened after process exit.
            yield None

        def stall_seconds(self):
            return 0.0

        def wait(self, **kwargs):
            return 0

        def poll(self):
            return 0

        def receipt(self):
            self.receipt_monotonic = self.ended_monotonic
            return streams.SessionReceipt(
                1 if mode in ("failures", "startup-failures") else 0,
                "inference_admission_refused"
                if mode == "admission-refused"
                else "provider_terminal_failure"
                if mode == "provider-failure"
                else "error_result"
                if mode in ("failures", "startup-failures")
                else "role_handoff"
                if mode == "closed-handoff" and len(requests) == 1
                else "success",
                self.began,
                self.ended if self.ended is not None else now.value,
                0.0,
                (),
                (),
                0.0,
                mode != "startup-failures",
                is_error=mode
                in ("failures", "startup-failures", "admission-refused", "provider-failure"),
            )

        def send_prompt(self, message):
            pass

        def interrupt(self):
            pass

        def terminate(self, **kwargs):
            pass

        def kill(self):
            if mode == "orphan-role-close":
                return
            raise AssertionError("scripted completed segments should not be killed")

    def launch(request, *args, **kwargs):
        held = host.ledger.status("team-01")
        assert not held["frozen"] and held["active_seconds"] < 3600
        if request.resume:
            assert request.session_id == sessions[request.role]
        requests.append(request)
        if request.role == "engineer":
            # main is unset until freeze even though this fixture already completed a ticket.
            assert held["main"] is None and held["configurations"].get("main") == 1
            assert request.prompt.startswith("Preserve any already-completed main")
            assert "outstanding implementation and structural validation" in request.prompt
        return Handle(request)

    runner = coordinator.ResearchCoordinator(
        host,
        toolchain=tmp_path / "pin",
        cli=tmp_path / "cli",
        venv=tmp_path / "venv",
        evidence_root=tmp_path / "evidence",
        launch=launch,
    )
    frozen_checks = []

    def checks(team, held, state, state_path):
        frozen_checks.append(held)
        return {**state, "status": "finished"}

    monkeypatch.setattr(runner, "_frozen_checks", checks)
    if mode in ("admission-refused", "provider-failure"):
        atomic_json(
            host.root / "sessions/team-01.json",
            dict(
                team="team-01",
                role="researcher",
                sessions={},
                resumed=[],
                attempts=1,
                status="between_segments",
                message="retained earlier failed attempt",
            ),
        )
    result = runner.run_team(spec)
    held = host.ledger.status("team-01")
    assert not held["running"] and not held["tokens_reserved"]
    assert held["tokens_used"] == (11 if mode == "startup-failures" else 5 * len(requests))
    assert held["configurations"] == dict(main=1)
    if mode in ("processing-overhead", "delayed-consumption", "closed-handoff"):
        from crypto_trade.tournament.v9.clock import BudgetClock

        budget = BudgetClock.load(stage / "clock-state.json")
        assert sum(segment.charged_s for segment in budget.segments) == 3600
        assert budget.peek(now.value)["remaining_seconds"] == 0
        assert all(segment.credited_s == 0 for segment in budget.segments)
    if mode in ("admission-refused", "provider-failure"):
        from crypto_trade.tournament.v9.clock import BudgetClock

        assert result["status"] == (
            "inference_admission_refused"
            if mode == "admission-refused"
            else "provider_terminal_failure"
        )
        assert result["attempts"] == 1 and len(requests) == 1
        assert not held["frozen"] and not frozen_checks
        assert held["active_seconds"] == 10
        budget = BudgetClock.load(stage / "clock-state.json")
        assert sum(segment.charged_s for segment in budget.segments) == 10
        assert all(segment.credited_s == 0 for segment in budget.segments)
        assert runner.run_team(spec) == result and len(requests) == 1
    elif mode == "orphan-role-close":
        assert result["status"] == "organizer_recovery_required" and len(requests) == 1
        assert not held["frozen"] and not frozen_checks
        assert held["active_seconds"] == 1200
    elif mode in ("failures", "startup-failures"):
        assert result["status"] == "retry_limit_reached" and result["attempts"] == 3
        assert not held["frozen"] and not frozen_checks
        assert held["active_seconds"] == 30
    else:
        assert result["status"] == "finished" and result["attempts"] == 0
        assert held["frozen"] and held["main"] == main["identity"]
        assert len(frozen_checks) == 1
        assert held["active_seconds"] == (1200 if mode == "freeze" else 3600)
    if mode in ("handoff", "closed-handoff"):
        assert [(r.role, r.resume) for r in requests] == [
            ("researcher", False),
            ("engineer", False),
            ("engineer", True),
        ]
    elif mode == "startup-failures":
        assert [r.resume for r in requests] == [False, False, False]
        assert result["resumed"] == []
    elif mode == "orphan-role-close":
        assert [r.resume for r in requests] == [False]
    elif mode not in ("freeze", "admission-refused", "provider-failure"):
        assert [r.resume for r in requests] == [False, True, True]


def test_forward_qualification_waits_for_complete_frozen_year(tmp_path):
    workflow, decision = synthetic_workflow(tmp_path)
    result = workflow.qualify_forward("team-01", decision=decision)
    assert result["status"] == "pending_fresh_52_week_evidence"
    assert result["eight_week_checkpoint_is_operational"]


def test_exit_after_budget_snapshot_cannot_add_idle_stall_or_suspension(monkeypatch):
    import time

    from crypto_trade.tournament.v9 import coordinator, streams

    began = time.time()
    now = SimpleNamespace(wall=began, monotonic=100.0)
    clock = SimpleNamespace(time=lambda: now.wall, monotonic=lambda: now.monotonic, sleep=lambda s: None)
    monkeypatch.setattr(coordinator, "time", clock)
    meter = coordinator.SuspendMeter(clock.time, clock.monotonic)
    now.wall += 10
    now.monotonic += 10
    tracker = streams.StallTracker()
    tracker.feed(dict(type="system", subtype="api_retry"), 108.0)
    handle = SimpleNamespace(
        ended=None,
        ended_monotonic=None,
        monitor=SimpleNamespace(stall=tracker),
        stall_seconds=lambda: tracker.stalled_seconds + tracker.open_seconds(now.monotonic),
    )

    class ExitBetweenSnapshotAndRead:
        def __enter__(self):
            pass

        def __exit__(self, *args):
            handle.ended, handle.ended_monotonic = began + 11, 111.0
            now.wall, now.monotonic = began + 100, 113.0

    handle._end_lock = ExitBetweenSnapshotAndRead()
    observed_wall, stall, suspend = coordinator._budget_observation(handle, meter)
    assert handle.ended == began + 11  # The process exited as soon as the snapshot lock released.
    assert observed_wall == began + 10
    assert stall == 2.0 and suspend == 0.0


def test_fresh_qualification_cannot_clear_a_sticky_promotion_pause(tmp_path):
    workflow, decision = synthetic_workflow(tmp_path)
    atomic_json(
        workflow.root / "continuation/team-01.json",
        dict(
            through="2027-11-01T00:00:00Z",
            scenarios={str(cost): dict(decision="promotion_paused") for cost in (1.0, 2.0)},
        ),
    )
    result = workflow.qualify_forward("team-01", decision=decision)
    assert result["status"] == "promotion_paused"
    assert result["independent_disposition_required"]


def test_identical_team_configurations_run_independently_and_keep_own_cache(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    host, rules, _ = service(tmp_path, monkeypatch)
    host.ledger.preregister("team-02", rules)
    host.ledger.approve_preregistration("team-02", "synthetic review")
    host.ledger.start("team-02")
    source = tmp_path / "strategy.py"
    source.write_text("def build_strategy(configuration):\n    return None\n")
    barrier = Barrier(2)

    def run(team, path, configuration, identity):
        barrier.wait(timeout=5)
        return dict(identity=identity, team=team, configuration=configuration)

    monkeypatch.setattr(host, "_run", run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda team: host.evaluate(team, source, {}), ("team-01", "team-02"))
        )
    assert results[0]["identity"] != results[1]["identity"]
    for result in results:
        assert host.evaluate(result["team"], source, {}) == result


def test_standard_preregistration_is_approved_without_stalling_the_team(tmp_path, monkeypatch):
    host, rules, _ = service(tmp_path, monkeypatch)
    host.ledger.start("team-02")
    host.preregister("team-02", rules)
    ticket = host.ledger.begin_configuration("team-02", "first", "main")
    assert ticket["status"] == "begun"
    bad = {**rules, "robustness": [dict(parameter="span", relative=0.001)] * 4}
    with pytest.raises(ValueError):
        host.preregister("team-03", bad)


def test_participant_cli_is_on_session_path_with_the_pinned_python(tmp_path):
    import os
    import subprocess

    from crypto_trade.tournament.v9 import jail, runtime
    from crypto_trade.tournament.v9.export import export_kit

    kit = tmp_path / "kit"
    python = Path.cwd() / ".venv/bin/python"
    export_kit(kit, python=python)
    environment = runtime.session_env(runtime.POLICY, venv=python.parent.parent)
    assert jail.JAIL_KIT + "/bin" in environment["PATH"].split(os.pathsep)
    completed = subprocess.run(
        [str(kit / "bin/t9"), "--help"],
        text=True,
        capture_output=True,
        env={**environment, "PYTHONPATH": str(kit)},
        timeout=5,
        check=True,
    )
    assert "preregister" in completed.stdout and "freeze" in completed.stdout


@pytest.mark.parametrize("resumed", [False, True])
def test_engineer_phase_requests_outstanding_work_without_rewriting_completed_main(resumed):
    from crypto_trade.tournament.v9.coordinator import _phase_prompt

    # A completed, unfrozen ticket does not set ledger.main. Wording remains conditional.
    text = _phase_prompt("engineer", dict(main=None, configurations=dict(main=1)), resumed)
    assert "Preserve any already-completed main" in text and "submission instructions" in text
    assert "outstanding implementation and structural validation" in text
    assert "declared mechanism" in text and "precommitted artifacts" in text
    assert "strategy research" not in text


@pytest.mark.parametrize("role", ["researcher", "engineer"])
def test_time_warnings_steer_only_information_and_preserve_the_existing_wait_task(
    tmp_path, monkeypatch, role
):
    import time

    from tests.tournament.v9.test_codex_raw_events import THREAD, TURN, Wire

    from crypto_trade.tournament.v9 import coordinator, launch_rehearsal, runtime, streams
    from crypto_trade.tournament.v9.clock import BudgetClock

    host, _, _ = service(tmp_path, monkeypatch)
    host.ledger.stop("team-01")
    if role == "engineer":
        host.ledger.handoff("team-01", "engineer", "Retain pending foreground work")
        host.ledger.take_handoff("team-01")
    now = SimpleNamespace(value=time.time())
    began = now.value
    host.ledger.now = lambda: now.value
    with host.ledger.transaction() as db:
        db.execute("UPDATE teams SET seconds=0,credit=0 WHERE team='team-01'")
    monkeypatch.setattr(
        coordinator, "time", SimpleNamespace(time=lambda: now.value, monotonic=lambda: now.value, sleep=lambda s: None)
    )
    stage = tmp_path / "stage"
    public = stage / "clock"
    public.mkdir(parents=True)
    spec = SimpleNamespace(
        team="team-01",
        stage=stage,
        binds=[SimpleNamespace(target=runtime.jail.JAIL_CLOCK, source=public)],
    )
    atomic_json(
        host.root / "sessions/team-01.json",
        dict(
            team="team-01",
            role=role,
            sessions={},
            resumed=[],
            attempts=0,
            status="prepared",
            message="Keep the prescribed foreground wait",
        ),
    )
    warnings, controls, requests, wires = [], [], [], []

    class Handle:
        monitor = SimpleNamespace(init_ok=True, stall=streams.StallTracker())

        def __init__(self, wire):
            self.rpc = wire.rpc
            self.wire = wire

        def events(self, **kwargs):
            yield dict(type="system", subtype="init", session_id=THREAD)
            for elapsed in (1799, 1800, 2699, 2700, 3299, 3300, 3599, 3600):
                now.value = began + elapsed
                yield None

        def send_prompt(self, text):
            assert not controls
            assert runtime.SessionHandle.send_prompt(self, text) is True
            message = self.wire.sent[-1]
            assert message["method"] == "turn/steer"
            assert message["params"]["threadId"] == THREAD
            assert message["params"]["expectedTurnId"] == TURN
            assert message["params"]["input"] == [dict(type="text", text=text)]
            warnings.append((now.value - began, text))
            self.wire.reply("turn/steer", dict(turnId=TURN))

        def stall_seconds(self):
            return 0.0

        def wait(self, **kwargs):
            return 0

        def receipt(self):
            return streams.SessionReceipt(0, "success", began, now.value, 0.0, (), (), 0.0, True)

        def interrupt(self):
            assert now.value - began == 3600
            controls.append("deadline-interrupt")

        def terminate(self, **kwargs):
            assert now.value - began == 3600
            controls.append("deadline-terminate")

        def kill(self):
            raise AssertionError("time warnings cannot kill foreground work")

    def launch(request, *args, **kwargs):
        requests.append(request)
        wire = Wire(role=role)
        wire.request.prompt = request.prompt
        wire.bootstrap()
        wire.attest()
        wires.append(wire)
        return Handle(wire)

    monkeypatch.setattr(runtime, "launch", launch)
    transport = launch_rehearsal.ResearchTransport(
        tmp_path / "transport", host, max_wall_seconds=3600
    )
    runner = coordinator.ResearchCoordinator(
        host,
        toolchain=tmp_path / "pin",
        cli=tmp_path / "cli",
        venv=tmp_path / "venv",
        evidence_root=tmp_path / "evidence",
        launch=transport.launch,
    )
    state = runner.run_team(spec)
    assert state["status"] == "no_completed_main" and len(requests) == 1
    assert [elapsed for elapsed, _ in warnings] == [1800, 2700, 3300]
    assert [str(n) in text for n, (_, text) in zip((1800, 900, 300), warnings, strict=True)] == [
        True
    ] * 3
    for _, text in warnings:
        assert text.startswith("Informational shared active time:")
        assert "governing task, original host deadline" in text
        assert "freeze/wait rules still apply" in text
        assert "does not request freezing or terminating work" in text
        assert "SAME cell with functions.wait" in text and "terminate=false" in text
        assert "yield_time_ms=3600000" in text and "existing output bound" in text
        assert "Freeze a completed main" not in text and "terminate=true" not in text
    start = next(r for r in wires[0].sent if r.get("method") == "turn/start")
    task = start["params"]["input"][0]["text"]
    assert task.startswith(launch_rehearsal.PROTOCOL + "\n")
    assert "Do not call t9 freeze" in task and "If it yields, continue that SAME cell" in task
    budget = BudgetClock.load(stage / "clock-state.json")
    assert (
        sum(s.charged_s for s in budget.segments)
        == host.ledger.status("team-01")["active_seconds"]
        == 3600
    )
    assert all(s.credited_s == 0 for s in budget.segments)
    assert not host.ledger.status("team-01")["frozen"]
    assert controls == ["deadline-interrupt", "deadline-terminate"]
    assert not any(r.get("method") == "turn/interrupt" for r in wires[0].sent)
