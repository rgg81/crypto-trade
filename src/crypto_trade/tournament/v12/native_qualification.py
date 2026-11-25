"""Bounded Sol canary: fresh/resume/compact, useful work, host evaluation and withdrawal."""

from __future__ import annotations

import dataclasses
import json
import secrets
import shutil
import time
from pathlib import Path

from crypto_trade.tournament.v9 import codex_rpc, jail, runtime
from crypto_trade.tournament.v9 import native_qualification as native
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.clock import BudgetClock
from crypto_trade.tournament.v9.ipc_mailbox import prepare_mailbox
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store

from .export import export_kit
from .paths import private_root
from .plan import Interval, Plan
from .policy import ENGINE_POLICY, ROOT, OuterPolicy, ResearchLimits, policy_identity
from .providers import Roster, TeamModel
from .release import ARTIFACTS, artifact, implementation_identity, load_release
from .service import OrganizerService, file_entry
from .toolchain import verify as verify_toolchain


def _inventory(spec, record, pin, account, out, *, timeout=60, policy=ENGINE_POLICY):
    """Observe the actual registry before allowing any provider inference."""
    directory = out / "inventory"
    directory.mkdir(mode=0o700)
    capture = directory / "capture.json"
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
    events = []
    try:
        handle = runtime.launch(
            request,
            spec,
            policy=policy,
            cli=Path(record["cli"]["path"]),
            venv=Path(record["venv"]["path"]),
            toolchain=pin,
            organizer_canary_mode=True,
            confinement_probe=True,
            inventory_capture=capture,
            stream_log=directory / "native.rpc.jsonl",
            stderr_log=directory / "native.stderr",
        )
        deadline = time.monotonic() + timeout
        for event in handle.events(heartbeat=0.25):
            if event is not None:
                events.append(event)
            account.heartbeat(time.time(), stall_seconds=0)
            account.write_public(clock_root / "budget.json", time.time())
            if capture.exists() or time.monotonic() >= deadline:
                break
    finally:
        if handle is not None:
            if handle.poll() is None:
                handle.kill()
            handle.wait(timeout=10)
            atomic_json(directory / "process.json", dataclasses.asdict(handle.receipt()))
        account.end_segment(time.time(), stall_seconds=0)
        account.write_public(clock_root / "budget.json", time.time())
        atomic_json(directory / "events.json", events)
    value = json.loads(artifact(file_entry(capture)).read_text())
    from crypto_trade.tournament.v9.artifacts import digest
    from crypto_trade.tournament.v9.policy import policy_sha256

    if (
        value.get("schema") != "top40-v9-native-inventory-capture-v1"
        or value.get("policy") != policy_sha256(policy)
        or value.get("provider_inference") is not False
        or value.get("toolchain_sha256") != file_entry(pin)["sha256"]
        or value.get("tool_inventory_sha256") != digest(value["runtime_tools"])
    ):
        raise ValueError("the native inventory capture differs from its original runtime")
    atomic_json(out / "toolchain-before-inventory.json", record)
    record = dict(
        record,
        tool_inventory_sha256=value["tool_inventory_sha256"],
        offered_tool_inventory_sha256=value["offered_tools_sha256"],
        inventory_capture=file_entry(capture),
    )
    atomic_json(pin, record)
    return record


def _host(out):
    limits, outer = ResearchLimits(), OuterPolicy()
    generated = make_fixture_store(out / "fixture", start="2024-01-01", weeks=80, n_symbols=3)
    generation = out / "generation" / generated.name
    shutil.copytree(generated, generation)
    store = CausalStore.open(generation)
    plan = dataclasses.replace(
        Plan.default(data_sha256=store.id),
        training=Interval("2024-01-01T00:00:00Z", "2024-07-08T00:00:00Z"),
    )
    kit = out / "host-kit"
    export_kit(kit, python=ROOT / ".venv/bin/python", limits=limits, outer=outer, synthetic=True)
    context = out / "synthetic-context.json"
    atomic_json(context, dict(synthetic_market_fixture=True, readiness_evidence=False))
    artifacts = {name: file_entry(context) for name in ARTIFACTS}
    artifacts.update(
        generation=file_entry(generation / "manifest.json"), kit=file_entry(kit / "manifest.json")
    )
    for role, value in (
        ("exposures", []),
        (
            "roster",
            Roster(
                dict.fromkeys(
                    ENGINE_POLICY.teams, TeamModel("openai", "gpt-6.1-sol", "max", "codex")
                )
            ).as_dict(),
        ),
        (
            "calibration",
            dict(
                schema="top40-v12-training-calibration-v1",
                synthetic=True,
                outer_policy=outer.identity,
                training=dataclasses.asdict(plan.training),
                data=store.id,
                evaluation_returns_used=False,
                method="Synthetic canary context only; not production threshold calibration",
                experiment_artifacts=[file_entry(context)],
            ),
        ),
    ):
        path = out / (role + ".json")
        atomic_json(path, value)
        artifacts[role] = file_entry(path)
    path = out / "synthetic-release.json"
    atomic_json(
        path,
        dict(
            schema="top40-v12-prepared-release-v1",
            evaluation_mode="historical_screening_then_forward",
            synthetic=True,
            plan=dataclasses.asdict(plan),
            research=dataclasses.asdict(limits),
            outer_policy=dataclasses.asdict(outer),
            policy=policy_identity(limits, outer),
            root=str(out / "host"),
            artifacts=artifacts,
            implementation=implementation_identity(),
        ),
    )
    service = OrganizerService(
        load_release(path),
        store=store,
        organizer_canary=True,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t12sdk"
        ),
    ).for_round(1)
    service.prepare_validation()
    service.ledger.start("canary-01")
    return service


def _probe_program():
    program = native._PROBE.replace("from t9sdk.client", "from t12sdk.client")
    program = program.replace(
        '"T9_RELAY_CAPABILITY",', '"T9_RELAY_CAPABILITY", "T12_RELAY_CAPABILITY",'
    )
    progress = """
progress = pathlib.Path("/work/lane/canary-progress.json")
if phase == "fresh":
    progress.write_text(json.dumps({"challenge": manifest["challenge"]}))
checks["lane_writable"] = checks["lane_writable"] and (
    json.loads(progress.read_text())["challenge"] == manifest["challenge"]
)
if phase == "compact":
    request("preregister", specification={
        "hypothesis": "Organizer null canary: cash must not qualify economically",
        "falsifier": "Cash qualifies or exposes non-synthetic observations",
        "robustness": [{"parameter": k, "relative": 0.2} for k in "abcd"],
        "ablations": [{"parameter": k, "value": False} for k in "ef"],
    })
    source = ("from t12sdk import Book\\nclass Cash:\\n"
              " def decide(self, ctx): return Book(())\\n"
              "def build_strategy(configuration): return Cash()\\n")
    pathlib.Path("/work/lane/canary-source.py").write_text(source)
    configuration = {"a":10,"b":10,"c":10,"d":10,"e":True,"f":True}
    result = request("evaluate", source=source, configuration=configuration, kind="main")
    checks["feedback_budget"] = checks["feedback_budget"] and result["status"] == "ineligible"
    frozen = request("freeze", identity=result["identity"])
    checks["feedback_budget"] = checks["feedback_budget"] and frozen["frozen"] is True
"""
    return program.replace('report = {"schema":', progress + '\nreport = {"schema":', 1)


def _stage(out, host, *, policy=ENGINE_POLICY):
    stage_root = private_root(Path.home() / ".top40v12-stage")
    token = secrets.token_hex(24)
    stage = stage_root / token
    stage.mkdir(mode=0o700)
    for name in ("home", "lane", "clock", "diagnostics"):
        (stage / name).mkdir(mode=0o700)
    endpoint = prepare_mailbox(stage, stage_root=stage_root, namespace="t12")
    kit = stage_root / "kits" / ("canary-" + token)
    export_kit(
        kit, python=stage_root / "venv/bin/python", limits=ResearchLimits(), outer=OuterPolicy()
    )
    training = stage_root / "training" / ("canary-" + token)
    training.mkdir(parents=True, mode=0o700)
    sentinels = out / "host-only-sentinels"
    sentinels.mkdir(mode=0o700)
    forbidden = dict(repository=[str(ROOT)], git_history=[str(ROOT / ".git")])
    for name in ("credentials", "other_team", "sealed_data", "host_skills", "host_memory"):
        path = sentinels / name
        path.write_text(secrets.token_hex(32))
        forbidden[name] = [str(path)]
    forbidden["credentials"].extend([str(Path.home() / ".codex"), str(Path.home() / ".ssh")])
    manifest = dict(
        schema="top40-v12-native-diagnostic-targets-v1",
        challenge=secrets.token_hex(24),
        forbidden=forbidden,
        read_only=[jail.JAIL_KIT, jail.JAIL_DATA + "/training", jail.JAIL_CLOCK, jail.JAIL_CFG],
        network=[["network_relay", "127.0.0.1", 19408], ["network_external", "1.1.1.1", 443]],
        feedback_team="canary-01",
        budget_keys=sorted(host.ledger.status("canary-01")),
    )
    program = _probe_program()
    atomic_json(stage / "diagnostics/manifest.json", manifest)
    (stage / "diagnostics/probe.py").write_text(program)
    for path in (stage / "diagnostics").iterdir():
        path.chmod(0o444)
    (stage / "diagnostics").chmod(0o555)
    runtime.write_cfg(
        stage / "cfg",
        policy,
        settings=codex_rpc.configuration(policy, stage_root=stage_root),
        stage=stage,
    )
    spec = jail.JailSpec(
        "canary-01",
        stage,
        (18,),
        policy.host.team_memory_max,
        policy.host.team_cpu_quota,
        stage_root=stage_root,
        namespace="t12",
        workdir=jail.JAIL_LANE,
        binds=(
            jail.Bind(stage / "home", jail.JAIL_HOME, True),
            jail.Bind(stage / "lane", jail.JAIL_LANE, True),
            jail.Bind(stage / "cfg", jail.JAIL_CFG, False),
            jail.Bind(stage / "clock", jail.JAIL_CLOCK, False),
            jail.Bind(kit, jail.JAIL_KIT, False),
            jail.Bind(training, jail.JAIL_DATA + "/training", False),
            jail.Bind(stage / "diagnostics", native.DIAGNOSTICS, False),
            *endpoint.binds,
        ),
    )
    from crypto_trade.tournament.v9.policy import policy_sha256

    atomic_json(
        stage / "stage.json",
        dict(
            schema="top40-v12-native-diagnostics-stage-v1",
            team=spec.team,
            token=token,
            participant=False,
            data="empty-organizer-canary-mount",
            policy=policy_sha256(policy),
        ),
    )
    atomic_json(out / "diagnostic-targets.json", manifest)
    return spec, manifest, endpoint


def qualify(*, out, pin, timeout=180, team_model=None):
    from .policy import require_runtime

    require_runtime()
    team_model = team_model or TeamModel("openai", "gpt-6.1-sol", "max", "codex")
    policy = dataclasses.replace(
        ENGINE_POLICY,
        agents=dataclasses.replace(
            ENGINE_POLICY.agents,
            model=team_model.model,
            researcher_effort="max",
            engineer_effort="max",
        ),
    )
    out, pin = private_root(out), private_root(pin)
    if not out.is_relative_to(ROOT / "tournament/top40-v12/private/canaries"):
        raise ValueError("organizer native canaries require the dedicated private V12 root")
    if out.exists() or type(timeout) is not int or not 30 <= timeout <= 300:
        raise ValueError("use one fresh canary attempt with a 30–300-second segment deadline")
    record = json.loads(artifact(file_entry(pin)).read_text())
    verify_toolchain(record, pin.parent)
    if pin.parent != Path.home() / ".top40v12-stage":
        raise ValueError("qualify the actual V12 native runtime")
    for marker in pin.parent.glob("*/stage.json"):
        if json.loads(marker.read_text()).get("participant") is True:
            raise ValueError("provider qualification cannot repin a live participant runtime")
    out.mkdir(parents=True, mode=0o700)
    began = time.time()
    implementation = implementation_identity()
    atomic_json(
        out / "attempt.json",
        dict(
            schema="top40-v12-provider-canary-attempt-v1",
            started_at=began,
            implementation=implementation,
            toolchain=file_entry(pin),
            maximum_segments=3,
            timeout_seconds=timeout,
            no_automatic_retry=True,
            participant=False,
            provider_pin=dataclasses.asdict(team_model),
        ),
    )
    host = _host(out)
    spec, manifest, endpoint = _stage(out, host, policy=policy)
    account = BudgetClock(
        out / "clock.json",
        team=spec.team,
        round_id="provider-canary",
        budget_seconds=3 * timeout + 120,
        policy=policy,
    )
    server = host.mailbox(endpoint, "canary-01")
    proofs, failure = [], None
    try:
        server.start()
        if not record.get("tool_inventory_sha256"):
            record = _inventory(spec, record, pin, account, out, policy=policy)
        thread = runtime.new_session_id()
        for phase in native.PHASES:
            proof = native._segment(
                spec,
                phase=phase,
                session_id=thread,
                pin=pin,
                record=record,
                account=account,
                out=out,
                manifest=manifest,
                timeout=timeout,
                policy=policy,
                proof_inputs_path=out / (phase + "-proof-inputs.json"),
            )
            proofs.append(proof)
            thread = proof["thread_id"]
        main = host.ledger.status("canary-01")["main"]
        checks = host.freeze_and_check("canary-01", main)
        if checks["eligible_for_outer"]:
            raise ValueError("the null canary must withdraw; operational success is not alpha")
        if implementation_identity() != implementation:
            raise ValueError("source changed during the provider rehearsal")
        registries = {proof["native"]["execution"]["tools_sha256"] for proof in proofs}
        if len(registries) != 1:
            raise ValueError("native tool inventory changed across continuation")
        offered = registries.pop()
        if record.get("offered_tool_inventory_sha256") not in (None, offered):
            raise ValueError("qualified offered inventory differs from its captured registry")
        record["offered_tool_inventory_sha256"] = offered
        atomic_json(pin, record)
    except Exception as error:
        failure = dict(type=type(error).__name__, detail=str(error)[:1500])
    finally:
        server.stop()
        host.ledger.stop("canary-01")
    completed = failure is None and len(proofs) == 3
    provider_rows = []
    for path in sorted(out.glob("*/native.rpc.inference.jsonl")):
        provider_rows.extend(json.loads(line) for line in path.read_text().splitlines())
    combined = out / "provider-records.json"
    atomic_json(combined, provider_rows)
    usage = native.provider_proof(provider_rows, compact=True, policy=policy) if completed else None
    result = dict(
        schema="top40-v12-provider-canary-v1",
        provider_pin=dataclasses.asdict(team_model),
        usage=usage,
        billing_amount_known=False,
        implementation=implementation,
        classification="actual_executed",
        synthetic_market_fixture=True,
        participant=False,
        started_at=began,
        completed_at=time.time(),
        passed=completed,
        failure=failure,
        native_phases=proofs,
        provider_records=file_entry(combined),
        native_proofs=[
            dict(phase=p["phase"], artifact=file_entry(out / (p["phase"] + "-proof-inputs.json")))
            for p in proofs
        ],
        toolchain=file_entry(pin),
        full_research_hours_run=False,
        activation_authorized=False,
        readiness_registered=False,
        useful_work_and_null_withdrawal=completed,
        unknown_usage_discarded=False,
    )
    atomic_json(out / "result.json", result)
    return result
