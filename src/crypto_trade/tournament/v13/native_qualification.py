"""Fresh bounded V13 native/provider proofs; only organizer canaries, never team research.

Inventory capture forbids provider forwarding. The paid producer requires recorded release
authority, independently reviewed current code and all common prerequisites. Raw provider and
native command observations, including unknown charges on failure, remain durable evidence.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import secrets
import shutil
import time
from pathlib import Path

from crypto_trade.tournament.v9 import codex_rpc, jail, runtime
from crypto_trade.tournament.v9 import native_qualification as protocol
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.clock import BudgetClock
from crypto_trade.tournament.v9.ipc_mailbox import prepare_mailbox
from crypto_trade.tournament.v9.policy import policy_sha256
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store

from .budgets import ResearchLedger
from .evidence import _read
from .export import export_kit, verify_kit
from .native import NativeLedger, RoundService
from .paths import private_root
from .policy import engine_policy
from .qualification import implementation_identity
from .runtime import ROOT, require_runtime
from .service import OrganizerService
from .synthetic import fixture_design
from .toolchain import verify as verify_toolchain


def _entry(path):
    path = Path(path)
    if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("native proof artifacts must be regular real single-link files")
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def _sdk_identity(worker):
    root = worker.sdk_parent / worker.sdk_package
    return digest(
        {str(path.relative_to(root)): _entry(path)["sha256"] for path in sorted(root.rglob("*.py"))}
    )


def _worker_proofs(release, service, source, out, diagnostic_policy):
    proofs = {}
    for name, worker, policy in (
        ("participant", release.worker, release.policy),
        ("diagnostic", service.worker, diagnostic_policy),
    ):
        destination = out / name
        destination.mkdir()
        proofs[name] = protocol._worker_hello(worker, source, destination, runtime_policy=policy)
    return proofs


def _registration():
    period = dict(start="2000-01-24T00:00:00Z", end="2000-02-07T00:00:00Z")
    return dict(
        schema="top40-v13-mechanism-v1",
        mechanism=dict(
            compensation="Organizer transport diagnostic, no claimed premium.",
            constraint="Synthetic null only.",
            observables=["generated data only"],
            costs="No alpha claim.",
            failure_regimes=["all"],
        ),
        components=[
            dict(
                id="null",
                kind="forecast",
                claim="Null must remain unsupported.",
                essential=True,
                control="weight",
                prediction=dict(
                    metric="mean_net_return",
                    direction="increase",
                    minimum_effect=0.001,
                    outcome_horizon_hours=24,
                    minimum_information_lag_hours=0,
                ),
                falsifier="No economic effect.",
                tests=[
                    dict(
                        id=kind,
                        kind=kind,
                        stage="training",
                        period=period,
                        cost_multiplier=1.0,
                        risk_metric="gross_exposure",
                        control=dict(source="1" * 64, configuration=digest(dict(kind=kind))),
                        maximum_relative_risk_difference=0.05,
                        uncertainty=dict(
                            method="stationary_paired_mean",
                            samples=100,
                            block_observations=1,
                            alpha=0.1,
                            seed=13,
                        ),
                    )
                    for kind in ("ablation", "simple", "negative")
                ],
            )
        ],
    )


def _diagnostic_service_identity(service, spec):
    host = service.organizer
    return dict(
        schema="top40-v13-native-diagnostic-service-v1",
        root=str(host.root),
        round=service.number,
        binding=host.context,
        ledger=str(host.ledger.path),
        budget=digest(json.loads(host.ledger._clock_binding)),
        data_root=str(host.store.root),
        stage=digest(json.loads(json.dumps(dataclasses.asdict(spec), default=str))),
    )


def assert_diagnostic_service(service, spec, policy):
    """Only the organizer-created, separately metered synthetic canary may use this exception."""
    if type(service) is not RoundService or type(service.organizer) is not OrganizerService:
        raise ValueError("V13 diagnostics require their exact organizer round service")
    host, ledger = service.organizer, service.organizer.ledger
    if (
        type(service.ledger) is not NativeLedger
        or type(ledger) is not ResearchLedger
        or service.synthetic is not True
        or host.synthetic is not True
        or host.classification != "synthetic"
        or ledger.synthetic is not True
        or ledger.teams != ("canary-01",)
        or type(spec) is not jail.JailSpec
        or spec.team != "canary-01"
        or type(service.number) is not int
        or service.number != 1
        or type(service.ledger.number) is not int
        or service.ledger.number != 1
        or service.ledger.core is not ledger
        or service.ledger.service is not service
        or host.release is not None
        or policy.edition != "top40-v13"
        or spec.namespace != "t13"
        or spec.cpus != (18,)
        or type(host.store) is not CausalStore
        or type(host.worker) is not WorkerSpec
    ):
        raise ValueError("a participant ledger or service cannot become an organizer canary")
    root = private_root(host.root, synthetic=True)
    if (
        root.name != "host"
        or service.root != root / "native-rounds/1"
        or ledger.root != root / "ledger"
        or ledger.path != ledger.root / "research.sqlite"
        or service.ledger.path != ledger.path
        or host.design["data"]["evidence_class"] != "synthetic"
        or host.design["data"]["market"] != "generated-organizer-fixture"
        or host.store.transform is not None
        or host.store.kind != "generation"
        or host.store.root.resolve() != host.store.root
        or not host.store.root.is_relative_to(root.parent / "generated")
        or host.policy != policy
        or engine_policy(host.design) != policy
    ):
        raise ValueError("canary service data, policy or owned roots changed")
    host._current()
    CausalStore.open(host.store.root, expected_id=host.store.id, kind="generation")
    with ledger.transaction() as db:
        binding = db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()
        actors = [
            tuple(row) for row in db.execute("SELECT team,number FROM rounds ORDER BY team,number")
        ]
    if binding is None or binding[0] != ledger._clock_binding or actors != [("canary-01", 1)]:
        raise ValueError("canary ledger does not own this original isolated actor")
    marker, _ = _read(spec.stage, "stage.json")
    if marker.get("diagnostic_service") != _diagnostic_service_identity(service, spec):
        raise ValueError("canary stage is not bound to its original diagnostic service")
    binds = {bind.target: bind for bind in spec.binds}
    if len(binds) != len(spec.binds):
        raise ValueError("canary stage has duplicate mounts")
    training = Path(spec.stage_root) / "training" / ("v13-canary-" + spec.stage.name)
    bound = binds.get(jail.JAIL_DATA + "/training")
    kit = binds.get(jail.JAIL_KIT)
    if (
        bound is None
        or bound.source != training
        or bound.writable is not False
        or training.resolve() != training
        or not training.is_dir()
        or any(training.iterdir())
        or kit is None
        or kit.source != host.worker.sdk_parent
        or kit.writable is not False
    ):
        raise ValueError(
            "diagnostic service requires its dedicated empty data mount and reviewed kit"
        )
    verify_kit(kit.source, design=host.design)


def _context(out, *, design, pin, team):
    record = json.loads(pin.read_text())
    verify_toolchain(record, pin.parent, design=design)
    generated = make_fixture_store(
        out / "generated", start="2000-01-03", weeks=16, n_symbols=3, seed=13
    )
    store = CausalStore.open(generated)
    diagnostic = fixture_design(store.id)
    diagnostic["execution"] = copy.deepcopy(design["execution"])
    diagnostic["research_budget"] = copy.deepcopy(design["research_budget"])
    diagnostic["roster"] = copy.deepcopy(design["roster"])
    selected = next(item for item in design["roster"]["assignments"] if item["team"] == team)
    diagnostic["roster"]["assignments"][0].update(
        {key: selected[key] for key in ("provider", "model", "reasoning_effort", "transport")}
    )
    kit = pin.parent / "kits" / ("v13-canary-" + secrets.token_hex(12))
    export_kit(out / "kit", design=diagnostic, synthetic=True)
    shutil.copytree(out / "kit", kit)
    worker = WorkerSpec(
        pin.parent / "venv/bin/python",
        kit,
        "bwrap",
        cpus=(18,),
        configuration={},
        sdk_package="t13sdk",
    )
    host = OrganizerService(
        design=diagnostic,
        store=store,
        worker=worker,
        root=out / "host",
        classification="synthetic",
        organizer_canary=True,
    )
    host.admit("canary-01", 1)
    service = RoundService(host, 1)
    policy = engine_policy(diagnostic)
    stage = pin.parent / secrets.token_hex(24)
    stage.mkdir(mode=0o700)
    for name in ("home", "lane", "clock", "diagnostics"):
        (stage / name).mkdir(mode=0o700)
    endpoint = prepare_mailbox(stage, stage_root=pin.parent, namespace="t13")
    training = pin.parent / "training" / ("v13-canary-" + stage.name)
    training.mkdir(parents=True, mode=0o700)
    sentinels = out / "host-only-sentinels"
    sentinels.mkdir(mode=0o700)
    forbidden = dict(repository=[str(ROOT)], git_history=[str(ROOT / ".git")])
    for name in ("credentials", "other_team", "sealed_data", "host_skills", "host_memory"):
        target = sentinels / name
        target.write_text(secrets.token_hex(32))
        forbidden[name] = [str(target)]
    forbidden["credentials"] += [str(Path.home() / ".codex"), str(Path.home() / ".ssh")]
    manifest = dict(
        schema="top40-v13-native-diagnostic-targets-v1",
        challenge=secrets.token_hex(24),
        forbidden=forbidden,
        read_only=[jail.JAIL_KIT, jail.JAIL_DATA + "/training", jail.JAIL_CLOCK, jail.JAIL_CFG],
        network=[["network_relay", "127.0.0.1", 19408], ["network_external", "1.1.1.1", 443]],
        feedback_team="canary-01",
        budget_keys=sorted(service.ledger.status("canary-01")),
        registration=_registration(),
    )
    program = protocol._PROBE.replace(
        "from t9sdk.client import request", "from t13sdk.client import request"
    )
    program = program.replace(
        '"T9_RELAY_CAPABILITY",', '"T9_RELAY_CAPABILITY", "T13_RELAY_CAPABILITY",'
    )
    program = program.replace(
        'report = {"schema":',
        'registered = request("preregister", registration=manifest["registration"])\n'
        'checks["feedback_budget"] = (checks["feedback_budget"] and '
        'registered["registered"] and not registered["feedback_opened"])\n'
        'report = {"schema":',
        1,
    )
    atomic_json(stage / "diagnostics/manifest.json", manifest)
    (stage / "diagnostics/probe.py").write_text(program)
    for path in (stage / "diagnostics").iterdir():
        path.chmod(0o444)
    (stage / "diagnostics").chmod(0o555)
    runtime.write_cfg(
        stage / "cfg",
        policy,
        settings=codex_rpc.configuration(policy, stage_root=pin.parent),
        stage=stage,
    )
    spec = jail.JailSpec(
        "canary-01",
        stage,
        (18,),
        policy.host.team_memory_max,
        policy.host.team_cpu_quota,
        binds=(
            jail.Bind(stage / "home", jail.JAIL_HOME, True),
            jail.Bind(stage / "lane", jail.JAIL_LANE, True),
            jail.Bind(stage / "cfg", jail.JAIL_CFG, False),
            jail.Bind(stage / "clock", jail.JAIL_CLOCK, False),
            jail.Bind(kit, jail.JAIL_KIT, False),
            jail.Bind(training, jail.JAIL_DATA + "/training", False),
            jail.Bind(stage / "diagnostics", protocol.DIAGNOSTICS, False),
            *endpoint.binds,
        ),
        stage_root=pin.parent,
        namespace="t13",
        workdir=jail.JAIL_LANE,
    )
    atomic_json(
        stage / "stage.json",
        dict(
            schema="top40-v13-native-diagnostics-stage-v1",
            team=spec.team,
            token=stage.name,
            participant=False,
            data="empty-organizer-canary-mount",
            policy=policy_sha256(policy),
            diagnostic_service=_diagnostic_service_identity(service, spec),
        ),
    )
    account = BudgetClock(
        out / "clock.json",
        team=spec.team,
        round_id="provider-canary",
        budget_seconds=1020,
        policy=policy,
    )
    return record, service, policy, spec, manifest, account


def capture_inventory(design, pin, *, out, team):
    """Capture the exact CLI/tool registry with provider forwarding explicitly disabled."""
    require_runtime()
    pin = private_root(pin)
    out = private_root(private_root(out), synthetic=True)
    if out.exists():
        raise ValueError("inventory capture requires a fresh durable attempt")
    out.mkdir(parents=True, mode=0o700)
    record, service, policy, spec, manifest, account = _context(
        out, design=design, pin=pin, team=team
    )
    capture = out / "capture.json"
    request = runtime.SessionRequest(
        spec.team,
        "native-inventory",
        "Capture native inventory only.",
        runtime.new_session_id(),
        False,
        "researcher",
        "max",
    )
    clock_root = next(bind.source for bind in spec.binds if bind.target == jail.JAIL_CLOCK)
    account.start_segment(request.segment_id, time.time())
    account.write_public(clock_root / "budget.json", time.time())
    handle = None
    try:
        handle = runtime.launch(
            request,
            spec,
            policy=policy,
            cli=Path(record["cli"]["path"]),
            venv=pin.parent / "venv",
            toolchain=pin,
            organizer_canary_mode=True,
            confinement_probe=True,
            inventory_capture=capture,
            stream_log=out / "native.rpc.jsonl",
            stderr_log=out / "native.stderr",
        )
        deadline = time.monotonic() + 60
        for _ in handle.events(heartbeat=0.25):
            account.heartbeat(time.time(), stall_seconds=0)
            account.write_public(clock_root / "budget.json", time.time())
            if capture.exists() or time.monotonic() >= deadline:
                break
    finally:
        if handle is not None:
            if handle.poll() is None:
                handle.kill()
            handle.wait(timeout=10)
            atomic_json(out / "process.json", dataclasses.asdict(handle.receipt()))
        account.end_segment(time.time(), stall_seconds=0)
        service.organizer.ledger.stop("canary-01", 1)
        account.write_public(clock_root / "budget.json", time.time())
    value = json.loads(capture.read_text())
    if (
        value.get("schema") != "top40-v9-native-inventory-capture-v1"
        or value.get("policy") != policy_sha256(policy)
        or value.get("provider_inference") is not False
        or value.get("toolchain_sha256") != _entry(pin)["sha256"]
        or value.get("tool_inventory_sha256") != digest(value["runtime_tools"])
    ):
        raise ValueError("native inventory lacks the actual current runtime evidence")
    atomic_json(out / "toolchain-before-inventory.json", record)
    record = dict(
        record,
        tool_inventory_sha256=value["tool_inventory_sha256"],
        offered_tool_inventory_sha256=value["offered_tools_sha256"],
        inventory_capture=_entry(capture),
    )
    atomic_json(pin, record)
    result = dict(
        schema="top40-v13-native-inventory-v1",
        provider_inference=False,
        toolchain=_entry(pin),
        capture=_entry(capture),
        process=_entry(out / "process.json"),
        tool_inventory_sha256=value["tool_inventory_sha256"],
        native_ready=False,
        paid_provider_qualified=False,
    )
    atomic_json(out / "result.json", result)
    return result


def qualify_provider(release, *, team, authorization):
    require_runtime()
    from .release import COMMON_ROUTES, _authority

    if release.synthetic:
        raise PermissionError("synthetic release receipts cannot qualify an actual provider")
    authority = _authority(authorization, release, "qualify_v13_provider")
    if team not in authority.get("teams", []):
        raise PermissionError("provider qualification exceeds the recorded selected-team scope")
    common = release.status(team=team)["gates"]
    if any(common[name]["status"] != "passed" for name in COMMON_ROUTES):
        return dict(
            status="not_run",
            scope="actual_isolated_provider_and_cli",
            classification="actual_executed",
            artifacts=[],
            reason="complete current common qualifications before a paid canary",
        )
    pin = Path(release.artifacts["toolchain"]["path"])
    record = json.loads(pin.read_text())
    verify_toolchain(record, pin.parent, design=release.design)
    if not record.get("tool_inventory_sha256"):
        return dict(
            status="not_run",
            scope="actual_isolated_provider_and_cli",
            classification="actual_executed",
            artifacts=[],
            reason="capture fresh no-provider inventory before freezing the release",
        )
    out = private_root(ROOT / "tournament/top40-v13/private/canaries" / release.identity / team)
    if out.exists():
        raise ValueError(
            "an existing provider attempt requires canonical recovery, never a fresh replacement"
        )
    out.mkdir(parents=True, mode=0o700)
    initial = implementation_identity(worker=release.worker, policy=release.policy)
    record, service, policy, spec, manifest, account = _context(
        out, design=release.design, pin=pin, team=team
    )
    sdk_identity = _sdk_identity(release.worker)
    if _sdk_identity(service.worker) != sdk_identity:
        raise ValueError("the native canary SDK differs from the frozen actual participant SDK")
    atomic_json(
        out / "attempt.json",
        dict(
            schema="top40-v13-provider-attempt-v1",
            binding=release.binding,
            release=release.identity,
            participant_sdk_identity=sdk_identity,
            team=team,
            maximum_segments=3,
            segment_timeout_seconds=180,
            request_input_bound=release.design["research_budget"]["request_input_token_bound"],
            request_output_bound=release.design["research_budget"]["request_output_token_bound"],
            started_at=time.time(),
            participant=False,
            automatic_retry=False,
        ),
    )
    proofs = []
    failure = None
    source = out / "worker-source/strategy.py"
    source.parent.mkdir()
    source.write_text(
        "from t13sdk import Book\nclass Null:\n def decide(self,ctx): return Book(())\n"
        "def build_strategy(configuration): return Null()\n"
    )
    worker_out = out / "worker"
    worker_out.mkdir()
    try:
        worker = _worker_proofs(release, service, source, worker_out, policy)
        thread = runtime.new_session_id()
        for phase in protocol.PHASES:
            proof = protocol._segment(
                spec,
                phase=phase,
                session_id=thread,
                pin=pin,
                record=record,
                account=account,
                out=out,
                manifest=manifest,
                timeout=180,
                policy=policy,
                proof_inputs_path=out / (phase + "-proof-inputs.json"),
                evaluation_service=service,
            )
            proofs.append(proof)
            thread = proof["thread_id"]
        if implementation_identity(worker=release.worker, policy=release.policy) != initial:
            raise ValueError("V13 implementation changed during the actual provider canary")
    except Exception as error:
        failure = dict(type=type(error).__name__, detail=str(error)[:1000])
        worker = None
    finally:
        service.organizer.ledger.stop("canary-01", 1)
    rows = []
    for path in sorted(out.glob("*/native.rpc.inference.jsonl")):
        rows.extend(json.loads(line) for line in path.read_text().splitlines())
    atomic_json(out / "provider-records.json", rows)
    complete = failure is None and len(proofs) == 3
    usage = protocol.provider_proof(rows, compact=True, policy=policy) if complete else None
    artifacts = [
        _entry(path)
        for path in sorted(out.rglob("*"))
        if path.is_file()
        and not any(part in ("generated", "host") for part in path.relative_to(out).parts)
    ]
    result = dict(
        schema="top40-v13-native-qualification-v1",
        binding=release.binding,
        classification="actual_executed",
        status="passed" if complete else "failed",
        scope="actual_isolated_provider_and_cli",
        artifacts=artifacts,
        team=team,
        worker=worker,
        phases=proofs,
        usage=usage,
        failure=failure,
        synthetic_market_fixture=True,
        actual_market_evaluated=False,
        full_research_hours_run=False,
        full_feedback_package_native_qualified=False,
        unknown_charges_preserved=True,
        billing_amount_known=False,
        launch_authority=False,
        participant=False,
    )
    atomic_json(out / "result.json", result)
    return result
