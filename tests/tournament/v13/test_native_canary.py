"""Real V13 diagnostic services reach local startup; no provider request is permitted."""

import dataclasses
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from crypto_trade.tournament.v9 import jail, model_relay, runtime
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.sdk.client import _mailbox_request
from crypto_trade.tournament.v13 import native_qualification as native
from crypto_trade.tournament.v13.runtime import ROOT

TOOLS = [
    {
        "type": "namespace",
        "name": "functions",
        "tools": [
            {"type": "function", "name": "exec_command", "description": "local diagnostic command"},
            {"type": "custom", "name": "apply_patch", "description": "local patch"},
        ],
    }
]


@pytest.fixture
def diagnostic(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("s")
    (root / "venv").mkdir()
    (root / "venv/pyvenv.cfg").write_text("home = /not-executed\n")
    pin = root / "toolchain.json"
    record = dict(
        venv=dict(path=str(root / "venv")),
        cli=dict(path=str(root / "bin/codex")),
        tool_inventory_sha256=digest(TOOLS),
    )
    atomic_json(pin, record)
    monkeypatch.setattr(native, "verify_toolchain", lambda *args, **kwargs: None)
    public = json.loads((ROOT / "tournament/top40-v13/design.json").read_text())
    out = root / "private"
    out.mkdir()
    record, service, policy, spec, manifest, account = native._context(
        out, design=public, pin=pin, team="team-01"
    )
    request = runtime.SessionRequest(
        "canary-01",
        "local-startup",
        "diagnostic only",
        runtime.new_session_id(),
        False,
        "researcher",
        "max",
    )
    public_clock = next(bind.source for bind in spec.binds if bind.target == jail.JAIL_CLOCK)
    account.start_segment(request.segment_id, time.time())
    account.write_public(public_clock / "budget.json", time.time())
    return SimpleNamespace(
        root=root,
        pin=pin,
        record=record,
        service=service,
        policy=policy,
        spec=spec,
        request=request,
        account=account,
        manifest=manifest,
    )


def launch(diagnostic, **changes):
    return runtime.launch(
        diagnostic.request,
        diagnostic.spec,
        policy=changes.pop("policy", diagnostic.policy),
        cli=diagnostic.root / "bin/codex",
        venv=diagnostic.root / "venv",
        toolchain=diagnostic.pin,
        confinement_probe=True,
        organizer_canary_mode=True,
        evaluation_service=changes.pop("evaluation_service", diagnostic.service),
        stream_log=diagnostic.root / "private/session.jsonl",
        **changes,
    )


@pytest.mark.parametrize("inventory", [False, True])
def test_exact_diagnostic_service_reaches_mailbox_and_native_inventory_before_provider(
    diagnostic, monkeypatch, inventory
):
    for name in (
        "verify_pinned_cli",
        "verify_runtime_release",
        "assert_home_untampered",
        "assert_jail_ready",
    ):
        monkeypatch.setattr(jail, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(jail, "jail_argv", lambda *args, **kwargs: ["no-process-fixture"])
    monkeypatch.setattr(jail, "host_plumbing_env", lambda: {})
    monkeypatch.setattr(runtime, "assert_cfg_covered", lambda *args: None)
    process = SimpleNamespace(
        stdin=io.BytesIO(),
        stdout=None,
        stderr=None,
        pid=12345,
        poll=lambda: 0,
        wait=lambda **kwargs: 0,
    )
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(model_relay.ModelRelay, "start", lambda self, pid: None)
    provider = Mock(
        side_effect=AssertionError("local startup must not obtain provider credentials")
    )

    class Handle:
        def __init__(self, *args, **kwargs):
            self.rpc, self.relay = kwargs["rpc"], kwargs["relay"]
            if not inventory:
                self.relay.credentials = provider
            self.events = []

        def emit(self, events):
            self.events.extend(events)

        def kill(self):
            pass

    monkeypatch.setattr(runtime, "SessionHandle", Handle)
    capture = diagnostic.root / "private/inventory.json"
    handle = (
        launch(diagnostic, evaluation_service=None, inventory_capture=capture)
        if inventory
        else launch(diagnostic)
    )
    try:
        if not inventory:
            assert handle.relay.research_ledger is diagnostic.service.ledger
            assert handle.relay.research_context.team == "canary-01"
            assert (
                handle.relay.request_output_bound
                == diagnostic.service.organizer.design["research_budget"][
                    "request_output_token_bound"
                ]
            )
            endpoint = handle.relay.owned_services[0].endpoint
            result = _mailbox_request(
                str(endpoint.root),
                b'{"operation":"budget"}\n',
                response_schema="top40-v13-mailbox-response-v1",
                request_timeout=2,
            )
            assert result["ok"] and result["result"]["team"] == "canary-01"
        else:
            assert handle.relay.research_ledger is None and not handle.relay.owned_services

        def reply(method, result):
            number = next(key for key, value in handle.rpc._pending.items() if value == method)
            assert handle.rpc.feed(dict(id=number, result=result)) == []

        reply("initialize", dict(userAgent="codex/" + diagnostic.policy.agents.cli_version))
        reply("config/read", dict(config=handle.rpc.expected))
        reply("skills/list", dict(data=[dict(skills=[], errors=[])]))
        reply("plugin/installed", dict(marketplaces=[], marketplaceLoadErrors=[]))
        reply("mcpServerStatus/list", dict(data=[], nextCursor=None))
        reply(
            "thread/start",
            dict(
                thread=dict(
                    id=diagnostic.request.session_id,
                    turns=[],
                    forkedFromId=None,
                    parentThreadId=None,
                ),
                model=diagnostic.policy.agents.model,
                modelProvider="t9-relay",
                reasoningEffort="max",
                approvalPolicy="never",
                cwd=jail.JAIL_LANE,
                sandbox=dict(
                    type="workspaceWrite",
                    networkAccess=False,
                    writableRoots=[],
                    excludeTmpdirEnvVar=True,
                    excludeSlashTmp=True,
                ),
                runtimeWorkspaceRoots=[jail.JAIL_LANE],
                instructionSources=[],
            ),
        )
        offered = model_relay.scoped_request({"tools": TOOLS}, expected_tools_sha=digest(TOOLS))[
            "tools"
        ]
        if inventory:
            with pytest.raises(model_relay.RelayError, match="provider inference is disabled"):
                handle.relay.on_request(TOOLS, offered, digest(offered), False)
            assert json.loads(capture.read_text())["provider_inference"] is False
            with pytest.raises(model_relay.RelayError, match="never forwards"):
                handle.relay.credentials()
        else:
            handle.relay.on_request(TOOLS, offered, digest(offered), False)
            assert handle.rpc.tools_attested
        assert handle.rpc.ready
        assert "organizer's isolated confinement canary" in handle.rpc.instructions
        provider.assert_not_called()
        with diagnostic.service.organizer.ledger.transaction() as db:
            assert db.execute("SELECT count(*) FROM requests").fetchone()[0] == 0
    finally:
        handle.relay.stop()


@pytest.mark.parametrize(
    "defect",
    [
        "arbitrary",
        "actual",
        "ordinary_ledger",
        "round",
        "boolean_round",
        "policy",
        "root",
        "stage",
        "nonempty_training",
        "different_training",
        "kit",
    ],
)
def test_diagnostic_service_exception_rejects_other_authority_before_relay_or_provider(
    diagnostic, monkeypatch, defect
):
    forbidden = Mock(
        side_effect=AssertionError("rejected authority must not reach runtime pins or provider")
    )
    monkeypatch.setattr(jail, "verify_pinned_cli", forbidden)
    monkeypatch.setattr(model_relay, "ModelRelay", forbidden)
    monkeypatch.setattr(runtime.subprocess, "Popen", forbidden)
    service, policy = diagnostic.service, diagnostic.policy
    if defect == "arbitrary":
        service = object()
    elif defect == "actual":
        service.organizer.synthetic = False
        service.organizer.classification = "actual_executed"
    elif defect == "ordinary_ledger":
        service.organizer.ledger.teams = policy.teams
    elif defect == "round":
        service.number = 2
    elif defect == "boolean_round":
        service.number = True
    elif defect == "policy":
        policy = dataclasses.replace(policy, limits=dataclasses.replace(policy.limits, gross=0.5))
    elif defect == "root":
        service.organizer.root = diagnostic.root / "another-host"
    elif defect == "stage":
        marker = diagnostic.spec.stage / "stage.json"
        value = json.loads(marker.read_text())
        value["participant"] = True
        atomic_json(marker, value)
    elif defect in ("nonempty_training", "different_training"):
        binding = next(
            bind for bind in diagnostic.spec.binds if bind.target == jail.JAIL_DATA + "/training"
        )
        if defect == "nonempty_training":
            (binding.source / "unexpected-market-data").write_text("not an empty canary")
        else:
            diagnostic.spec = dataclasses.replace(
                diagnostic.spec,
                binds=tuple(
                    dataclasses.replace(bind, source=diagnostic.root / "other-training")
                    if bind is binding
                    else bind
                    for bind in diagnostic.spec.binds
                ),
            )
    else:
        service.organizer.worker = dataclasses.replace(
            service.organizer.worker, sdk_parent=diagnostic.root / "other-kit"
        )
    with pytest.raises(runtime.SessionLaunchError, match="canary"):
        launch(diagnostic, evaluation_service=service, policy=policy)
    forbidden.assert_not_called()


def test_inventory_capture_still_forbids_any_diagnostic_evaluation_service(diagnostic, monkeypatch):
    forbidden = Mock(side_effect=AssertionError("inventory must not reach relay or provider"))
    monkeypatch.setattr(jail, "verify_pinned_cli", forbidden)
    with pytest.raises(runtime.SessionLaunchError, match="inventory capture requires"):
        launch(diagnostic, inventory_capture=diagnostic.root / "private/capture.json")
    forbidden.assert_not_called()
