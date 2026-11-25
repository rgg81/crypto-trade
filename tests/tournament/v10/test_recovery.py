import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.clock import BudgetClock
from crypto_trade.tournament.v10.budgets import ResearchLedger
from crypto_trade.tournament.v10.coordinator import ResearchCoordinator
from crypto_trade.tournament.v10.native_ledger import NativeLedger
from crypto_trade.tournament.v10.policy import ResearchLimits, runtime_policy
from crypto_trade.tournament.v10.recovery import reclaim_socket, recover
from crypto_trade.tournament.v10.service import file_entry


def ledger(tmp_path, now):
    limits = ResearchLimits(rounds=2, active_seconds=7200, configurations=24)
    return ResearchLedger(
        tmp_path, limits=limits, binding="recovery-test", synthetic=True, now=lambda: now[0]
    )


def test_relay_reclaims_only_an_owned_socket_with_no_listener(tmp_path):
    path = tmp_path / "relay.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen(1)
        with pytest.raises(BudgetExceeded, match="live"):
            reclaim_socket(path)
        assert path.exists()
    reclaim_socket(path)
    assert not path.exists()
    path.write_text("keep")
    with pytest.raises(BudgetExceeded, match="owned socket"):
        reclaim_socket(path)
    assert path.read_text() == "keep"


def test_each_research_round_has_its_own_hour_with_cumulative_usage(tmp_path):
    now = [100.0]
    core = ledger(tmp_path, now)
    core.start("team-01", 1)
    first = NativeLedger(core, 1)
    now[0] += 3600
    with pytest.raises(BudgetExceeded):
        first.handoff("team-01", "engineer", "too late")
    core.close_round("team-01", 1)
    with pytest.raises(BudgetExceeded):
        core.start("team-01", 1)
    core.start("team-01", 2)
    second = NativeLedger(core, 2)
    assert second.status("team-01")["active_seconds"] == 3600
    assert second.status("team-01")["round_active_seconds"] == 0
    now[0] += 3600
    assert second.status("team-01")["active_seconds"] == 7200
    with pytest.raises(BudgetExceeded):
        second.inference_context("team-01", "researcher")


def failed_request(core, tmp_path, *, known=False):
    core.start("team-01", 1)
    native = NativeLedger(core, 1)
    native.admit_inference(
        "team-01",
        "failed",
        input_bound=10,
        maximum_output=20,
        context=native.inference_context("team-01", "researcher"),
    )
    core.stop("team-01", 1)
    with core.transaction() as db:
        request = dict(db.execute("SELECT * FROM requests WHERE id='failed'").fetchone())
    receipt = tmp_path / "native.json"
    atomic_json(receipt, dict(exit_code=0, init_ok=True))
    log = tmp_path / "provider.jsonl"
    records = [dict(id="failed", event="provider_error", usage_known=known)]
    if known:
        records[0]["usage"] = dict(input_tokens=7, output_tokens=2)
    log.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    evidence = tmp_path / "closure.json"
    atomic_json(
        evidence,
        dict(
            schema="top40-v10-closed-inference-v1",
            owned_processes_reaped=True,
            request=request,
            native_receipt=file_entry(receipt),
            provider_records=file_entry(log),
        ),
    )
    return native, evidence


def test_closed_unknown_hold_survives_restart_and_does_not_block_new_work(tmp_path):
    now = [100.0]
    core = ledger(tmp_path, now)
    native, proof = failed_request(core, tmp_path)
    core.quarantine_inference("failed", evidence=file_entry(proof))
    core.quarantine_inference("failed", evidence=file_entry(proof))
    core = ledger(tmp_path, now)
    core.start("team-01", 1)
    native = NativeLedger(core, 1)
    status = native.status("team-01")
    assert status["tokens_reserved"] == status["tokens_quarantined_unknown"] == 30
    assert status["tokens_reserved_active"] == 0 and status["unknown_usage"]
    context = native.inference_context("team-01", "researcher")
    native.admit_inference("team-01", "new", input_bound=10, maximum_output=20, context=context)
    with pytest.raises(BudgetExceeded):
        native.admit_inference(
            "team-01", "parallel", input_bound=1, maximum_output=1, context=context
        )
    native.reconcile_inference("new", input_tokens=7, output_tokens=2)
    core.close_round("team-01", 1)
    core.start("team-01", 2)
    later = NativeLedger(core, 2)
    assert later.status("team-01")["tokens_used"] == 9
    assert later.status("team-01")["tokens_reserved"] == 30
    with pytest.raises(BudgetExceeded, match="overrun"):
        later.reconcile_inference("failed", input_tokens=31, output_tokens=0)
    assert later.status("team-01")["tokens_reserved"] == 0
    assert later.status("team-01")["tokens_used"] == 40
    assert later.status("team-01")["running"] is False
    with pytest.raises(BudgetExceeded):
        core.start("team-01", 2)


def test_known_usage_cannot_be_quarantined_instead_of_settled(tmp_path):
    core = ledger(tmp_path, [100.0])
    _, proof = failed_request(core, tmp_path, known=True)
    with pytest.raises(BudgetExceeded, match="reconciled"):
        core.quarantine_inference("failed", evidence=file_entry(proof))
    assert NativeLedger(core, 1).status("team-01")["tokens_reserved"] == 30


def host_stopped_request(core, tmp_path):
    native, evidence = failed_request(core, tmp_path)
    proof = json.loads(evidence.read_bytes())
    proof.pop("native_receipt")
    stage = tmp_path / "stage"
    stage.mkdir()
    files = {
        "original_state": tmp_path / "state.json",
        "stage_map": tmp_path / "stages.json",
        "ended_at_source": tmp_path / "journal.jsonl",
        "provider_records": tmp_path / "segment.inference.jsonl",
    }
    atomic_json(files["original_state"], dict(team="team-01", sessions={"researcher": "thread"}))
    atomic_json(
        files["stage_map"],
        dict(round=1, release="prior", stages={"team-01": dict(stage=str(stage))}),
    )
    atomic_json(
        files["ended_at_source"],
        dict(
            USER_UNIT="top40-v10-test.service",
            MESSAGE="Stopped test.",
            __REALTIME_TIMESTAMP="100000000",
        ),
    )
    atomic_json(
        files["provider_records"],
        dict(id="failed", event="request", at=100.0, scope=dict(thread_id="thread")),
    )
    stop = dict(
        schema="top40-v10-observed-host-stop-v1",
        team="team-01",
        round=1,
        release="prior",
        unit="top40-v10-test",
        ended_at=100.0,
        owned_processes_reaped=True,
        closed_segment=dict(segment_id="segment", ended=100.0),
        **{k: file_entry(v) for k, v in files.items() if k != "provider_records"},
    )
    stopfile = tmp_path / "stop.json"
    atomic_json(stopfile, stop)
    proof.update(
        host_stop=file_entry(stopfile), provider_records=file_entry(files["provider_records"])
    )
    atomic_json(evidence, proof)
    return native, evidence, stopfile, files


def test_host_stopped_actor_retains_unknown_usage_without_a_fabricated_native_receipt(tmp_path):
    core = ledger(tmp_path, [100.0])
    native, evidence, _, _ = host_stopped_request(core, tmp_path)
    core.quarantine_inference("failed", evidence=file_entry(evidence))
    status = native.status("team-01")
    assert status["tokens_reserved"] == status["tokens_quarantined_unknown"] == 30
    assert status["tokens_reserved_active"] == 0
    with core.transaction() as db:
        row = dict(db.execute("SELECT * FROM requests WHERE id='failed'").fetchone())
    assert row["used"] is None and row["status"] == "unknown"
    assert "native_receipt" not in json.loads(evidence.read_bytes())
    core.start("team-01", 1)
    native.admit_inference(
        "team-01",
        "new",
        input_bound=3,
        maximum_output=4,
        context=native.inference_context("team-01", "researcher"),
    )


@pytest.mark.parametrize(
    "change",
    [
        "team",
        "round",
        "segment",
        "ended",
        "unit",
        "scope",
        "journal",
        "state",
        "stage_round",
        "live_actor",
        "known",
        "known_flag",
        "both_receipts",
    ],
)
def test_host_stop_requires_exact_closed_actor_and_unknown_request(tmp_path, monkeypatch, change):
    core = ledger(tmp_path, [100.0])
    native, evidence, stopfile, files = host_stopped_request(core, tmp_path)
    proof = json.loads(evidence.read_bytes())
    stop = json.loads(stopfile.read_bytes())
    if change in ("team", "round", "ended", "unit"):
        stop[change if change != "ended" else "ended_at"] = {
            "team": "team-02",
            "round": 2,
            "ended": 101.0,
            "unit": "other-service",
        }[change]
    elif change == "segment":
        stop["closed_segment"]["segment_id"] = "other"
    elif change == "both_receipts":
        proof["native_receipt"] = file_entry(tmp_path / "native.json")
    elif change == "live_actor":

        def alive(stage):
            raise BudgetExceeded("an owned stage process is still alive")

        monkeypatch.setattr("crypto_trade.tournament.v10.recovery.require_closed", alive)
    elif change == "known_flag":
        records = [
            json.loads(files["provider_records"].read_bytes()),
            dict(id="failed", event="provider_error", usage_known=True),
        ]
        files["provider_records"].write_text(
            "\n".join(json.dumps(record) for record in records) + "\n"
        )
        proof["provider_records"] = file_entry(files["provider_records"])
    else:
        key = {
            "scope": "provider_records",
            "known": "provider_records",
            "journal": "ended_at_source",
            "state": "original_state",
            "stage_round": "stage_map",
        }[change]
        value = json.loads(files[key].read_bytes())
        if change == "scope":
            value["scope"]["thread_id"] = "other"
        elif change == "known":
            value["usage"] = dict(input_tokens=7, output_tokens=2)
        elif change == "journal":
            value["__REALTIME_TIMESTAMP"] = "99000000"
        elif change == "state":
            value["team"] = "team-02"
        elif change == "stage_round":
            value["round"] = 2
        atomic_json(files[key], value)
        if key == "provider_records":
            proof[key] = file_entry(files[key])
        else:
            stop[key] = file_entry(files[key])
    atomic_json(stopfile, stop)
    proof["host_stop"] = file_entry(stopfile)
    atomic_json(evidence, proof)
    with pytest.raises((BudgetExceeded, ValueError)):
        core.quarantine_inference("failed", evidence=file_entry(evidence))
    assert native.status("team-01")["tokens_reserved"] == 30
    assert native.status("team-01")["tokens_quarantined_unknown"] == 0


def test_startup_recovery_closes_clock_at_actual_stop_without_charging_downtime(tmp_path):
    now = [1793454000.0]
    core = ledger(tmp_path, now)
    core.start("team-01", 1)
    native = NativeLedger(core, 1)
    policy = runtime_policy(core.limits)
    path = tmp_path / "native-clocks/team-01.json"
    clock = BudgetClock(
        path, team="team-01", round_id="research", budget_seconds=3600, policy=policy
    )
    clock.start_segment("old", now[0])
    now[0] += 3
    core.stop("team-01", 1)
    state = tmp_path / "inner/rounds/1/sessions/team-01.json"
    state.parent.mkdir(parents=True)
    atomic_json(
        state,
        dict(
            team="team-01",
            role="researcher",
            sessions={"researcher": "same-thread"},
            status="organizer_recovery_required",
            message="",
        ),
    )
    now[0] += 80000
    organizer = SimpleNamespace(
        ledger=core,
        release=SimpleNamespace(limits=core.limits),
        _path=lambda *p: tmp_path.joinpath(*p),
    )
    service = SimpleNamespace(
        organizer=organizer, ledger=native, number=1, root=state.parent.parent
    )
    runner = ResearchCoordinator(
        service, toolchain=tmp_path, cli=tmp_path, venv=tmp_path, evidence_root=tmp_path
    )
    recover(runner, SimpleNamespace(team="team-01", stage=tmp_path / "stage"))
    restored = BudgetClock(
        path, team="team-01", round_id="research", budget_seconds=3600, policy=policy
    )
    assert restored.open_segment is None
    assert restored.remaining(now[0]) == 3597
    assert native.status("team-01")["active_seconds"] == 3
    saved = json.loads(state.read_bytes())
    assert saved["sessions"] == {"researcher": "same-thread"}
    assert saved["status"] == "between_segments"


def test_startup_exception_retains_diagnostics_and_closes_both_clocks(tmp_path):
    import time

    from crypto_trade.tournament.v9.coordinator import ResearchCoordinator as Lifecycle
    from crypto_trade.tournament.v9.jail import JAIL_CLOCK, Bind

    core = ResearchLedger(tmp_path, limits=ResearchLimits(), binding="startup", synthetic=True)
    core.prepare_round("team-01", 1)
    native = NativeLedger(core, 1)
    service = SimpleNamespace(
        ledger=native,
        number=1,
        checkpoint=0,
        root=tmp_path / "inner/rounds/1",
        organizer=SimpleNamespace(
            ledger=core,
            release=SimpleNamespace(limits=core.limits),
            _path=lambda *p: tmp_path.joinpath(*p),
        ),
    )
    runner = ResearchCoordinator(
        service, toolchain=tmp_path, cli=tmp_path, venv=tmp_path, evidence_root=tmp_path
    )

    def fail(*args, **kwargs):
        raise RuntimeError("private exception detail")

    runner.launch = fail
    spec = SimpleNamespace(
        team="team-01",
        stage=tmp_path / "stage",
        binds=(Bind(tmp_path / "public-clock", JAIL_CLOCK, False),),
    )
    state = Lifecycle.run_team(runner, spec)
    assert state["status"] == "organizer_recovery_required"
    incident = json.loads(Path(state["incident"]["path"]).read_bytes())
    assert incident["error_type"] == "RuntimeError" and incident["traceback"]
    assert "private exception detail" not in json.dumps(incident)
    clock = BudgetClock(
        runner._clock_path(spec),
        team="team-01",
        round_id="research",
        budget_seconds=3600,
        policy=runner.policy,
    )
    assert clock.open_segment is None
    assert 3590 < clock.remaining(time.time()) <= 3600
    assert not native.status("team-01")["running"]
