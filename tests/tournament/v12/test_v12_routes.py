"""New V12 boundaries and real recovery contracts, using only temporary state."""

import dataclasses
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v9 import hashchain, runtime
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v12 import paper_continuation as continuous
from crypto_trade.tournament.v12.budgets import ResearchLedger
from crypto_trade.tournament.v12.deepseek import ResponsesAdapter
from crypto_trade.tournament.v12.policy import ENGINE_POLICY, OuterPolicy, ResearchLimits
from crypto_trade.tournament.v12.providers import Roster, TeamModel
from crypto_trade.tournament.v12.recovery import publish_exact
from crypto_trade.tournament.v12.service import file_entry
from crypto_trade.tournament.v12.usage import decode_usage, estimate


def deepseek_body():
    return dict(
        model="deepseek-flash",
        reasoning=dict(effort="max"),
        store=False,
        max_output_tokens=100,
        input=[dict(role="user", content="synthetic")],
        tools=[dict(type="namespace", name="functions", tools=[dict(type="custom", name="exec")])],
    )


def test_deepseek_full_history_and_fresh_no_tool_compaction():
    body = deepseek_body()
    body["input"] += [
        dict(
            type="custom_tool_call",
            id="i",
            call_id="c",
            name="exec",
            namespace="functions",
            input="text(1)",
        ),
        dict(type="custom_tool_call_output", call_id="c", output="1"),
    ]
    adapter = ResponsesAdapter()
    adapter.prime(body)
    compact = {**body, "tools": [], "tool_choice": "none"}
    wire = adapter.request(compact)
    assert wire["tools"] == [] and wire["tool_choice"] == "none"
    assert len(wire["input"]) == 3
    assert wire["input"][1]["name"] == "functions__exec"
    assert json.loads(wire["input"][1]["arguments"]) == dict(input="text(1)")
    assert "previous_response_id" not in wire and "context_management" not in wire
    assert adapter.restore(
        dict(type="function_call", name="functions__exec", arguments='{"input":"text(1)"}')
    ) == dict(type="custom_tool_call", name="exec", namespace="functions", input="text(1)")


def test_deepseek_preserves_terminal_usage_before_bad_eof():
    adapter = ResponsesAdapter()
    adapter.request(deepseek_body())
    usage = dict(input_tokens=10, output_tokens=2, total_tokens=12)
    result = dict(id="r", model="deepseek-flash", status="completed", output=[], usage=usage)
    terminal = dict(type="response.completed", response=result)
    response = SimpleNamespace(
        iter_lines=lambda: iter(["data: " + json.dumps(terminal), "data: bad"])
    )
    stream = adapter.lines(response)
    observed = json.loads(next(stream)[6:])
    assert observed["response"]["usage"] == usage
    next(stream)
    with pytest.raises(ValueError):
        list(stream)


def test_deepseek_reservation_bounds_the_actual_replayed_wire_payload(tmp_path):
    from crypto_trade.tournament.v9.model_relay import ModelRelay

    body = deepseek_body()
    body["input"].append(
        dict(
            type="custom_tool_call",
            id="i",
            call_id="c",
            name="exec",
            namespace="functions",
            input="\\" * 5000,
        )
    )
    adapter = ResponsesAdapter()
    relay = ModelRelay(
        tmp_path / "socket",
        tmp_path / "usage.jsonl",
        model="deepseek-flash",
        effort="max",
        deadline=lambda: 9999999999,
        wire_adapter=adapter,
    )
    wire_bytes = len(json.dumps(adapter.request(body), ensure_ascii=True).encode())
    assert wire_bytes > len(json.dumps(body, ensure_ascii=True).encode()) + 4096
    assert relay._input_bound(body) >= wire_bytes + 4096


def test_billing_origin_does_not_turn_a_failed_request_into_known_usage(tmp_path):
    from crypto_trade.tournament.v9.model_relay import ModelRelay, RelayError

    log = tmp_path / "usage.jsonl"
    relay = ModelRelay(
        tmp_path / "socket",
        log,
        model="gpt-6.1-sol",
        effort="max",
        deadline=lambda: 9999999999,
        request_output_bound=65536,
    )
    with pytest.raises(RuntimeError, match="before usage"):
        with relay._failure_diagnostics("original", None, dict(billing_basis="subscription")):
            raise RelayError("transport failed before usage")
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert rows[-1]["usage_known"] is False
    assert rows[-1]["billing_basis"] == "subscription"


def test_both_models_use_v12_native_argv_without_changing_earlier_defaults():
    flash = TeamModel("deepseek", "deepseek-flash", "max", "deepseek", "DeepSeek-V4.1-Flash-1017")
    roster = Roster(dict.fromkeys(ENGINE_POLICY.teams, flash))
    policy = roster.team_policy("team-01", ResearchLimits())
    request = runtime.SessionRequest(
        "team-01", "test", "synthetic", runtime.new_session_id(), False, "researcher", "max"
    )
    assert "deepseek-flash" in " ".join(runtime.codex_argv(request, policy))
    with pytest.raises(ValueError, match="Sol model"):
        runtime.codex_argv(request, dataclasses.replace(policy, edition="top40-v11"))


@pytest.mark.parametrize("hour", [0, 1, 2, 3, 4, 10])
def test_forward_calendar_accounts_for_pending_pre_activation_execution(hour):
    monday = pd.Timestamp("2026-10-26", tz="UTC")
    weeks = continuous.forward_calendar(
        monday - pd.Timedelta(weeks=1),
        monday + pd.Timedelta(hours=hour),
        monday + pd.Timedelta(hours=12),
    )
    assert (monday in weeks) is (hour <= ENGINE_POLICY.lifecycle.execution_delay_hours)
    assert all(week.hour == 0 for week in weeks)


def test_acknowledgement_crash_preserves_exact_time_and_rejects_rollback(tmp_path, monkeypatch):
    stamp = pd.Timestamp("2026-10-26T01:00:00Z")
    monkeypatch.setattr(continuous.paper, "now", lambda: stamp)
    book = dict(decision_time="2026-10-26T00:00:00+00:00", positions=[])
    chain, books = continuous.acknowledge_books(tmp_path, [book], [])
    first = books[book["decision_time"]]
    # A crash after returned publication acknowledgement but before execution append.
    monkeypatch.setattr(continuous.paper, "now", lambda: stamp + pd.Timedelta(hours=1))
    _, restored = continuous.acknowledge_books(tmp_path, [book], [])
    assert restored[book["decision_time"]] == first
    assert len(hashchain.read_chain(tmp_path / "publication.jsonl")) == 1
    (tmp_path / "publication.jsonl").write_text("")
    with pytest.raises(ValueError, match="rolled back"):
        continuous.publication_state(tmp_path, [])
    assert chain


def test_execution_journal_cannot_lose_durable_head(tmp_path):
    atomic_json(tmp_path / "replay-baseline.json", dict(through="2026-10-26T00:00:00Z"))
    row = dict(through="2026-10-26T01:00:00Z", state=dict(holdings={}), rows={})
    chain = hashchain.append(tmp_path / "execution.jsonl", [row], chain=[])
    atomic_json(
        tmp_path / "execution-acknowledgement.json",
        dict(head=chain[0]["hash"], through=row["through"]),
    )
    assert continuous.stored(tmp_path)[1] == chain
    (tmp_path / "execution.jsonl").write_text("")
    with pytest.raises(ValueError, match="rolled back"):
        continuous.stored(tmp_path)


def test_ticket_replay_keeps_original_clock_and_count_and_rejects_second_attempt(tmp_path):
    now = [1000.0]
    core = ResearchLedger(
        tmp_path,
        limits=ResearchLimits(),
        binding=dict(release="r"),
        synthetic=True,
        now=lambda: now[0],
    )
    core.prepare_round("team-01", 1)
    core.start("team-01", 1)
    identity = "a" * 64
    core.begin_configuration("team-01", 1, identity, "main")
    core.finish_configuration("team-01", 1, identity, status="failed")
    now[0] += 10
    core.stop("team-01", 1)
    proof = tmp_path / "proof.json"
    atomic_json(
        proof,
        dict(
            schema="top40-v12-ticket-replay-v1",
            team="team-01",
            round=1,
            identity=identity,
            host_fault=True,
            budget_binding=json.loads(core._clock_binding),
        ),
    )
    core.authorize_ticket_replay("team-01", 1, identity, evidence=file_entry(proof))
    core.start("team-01", 1)
    assert core.begin_configuration("team-01", 1, identity, "main")["status"] == "begun"
    core.finish_configuration("team-01", 1, identity, status="complete", result_sha256="b" * 64)
    core.stop("team-01", 1)
    with core.transaction() as db:
        assert db.execute("SELECT count(*) FROM tickets").fetchone()[0] == 1
        assert core._row(db, "team-01", 1)["seconds"] == 10
    with pytest.raises(BudgetExceeded):
        core.authorize_ticket_replay("team-01", 1, identity, evidence=file_entry(proof))


def test_exact_publication_never_overwrites_committed_bytes(tmp_path):
    path = tmp_path / "output.csv"
    publish_exact(path, lambda p: p.write_text("one\n"))
    publish_exact(path, lambda p: p.write_text("one\n"))
    with pytest.raises(ValueError, match="already published"):
        publish_exact(path, lambda p: p.write_text("two\n"))
    assert path.read_text() == "one\n"


def test_usage_reasoning_is_part_of_output_and_invoices_remain_unknown():
    raw = dict(
        input_tokens=100,
        output_tokens=50,
        total_tokens=150,
        input_tokens_details=dict(cached_tokens=20),
        output_tokens_details=dict(reasoning_tokens=30),
    )
    tariff = dict(model="deepseek-flash", rates=[dict(input=0.3, cached_input=0.006, output=1.2)])
    value = estimate(raw, tariff, subscription=False)
    assert value["estimated_usd_range"][0] == pytest.approx(
        (80 * 0.3 + 20 * 0.006 + 50 * 1.2) / 1e6
    )
    assert value["actual_billed_usd"] is None and value["reasoning_tokens"] == 30
    assert (
        estimate(raw, tariff, subscription=None)["cost_class"]
        == "unknown_billing_basis_api_equivalent"
    )
    with pytest.raises(ValueError):
        decode_usage(raw | dict(total_tokens=180))


def test_v12_real_paths_are_protected():
    from tests.fixtures.top40v9.real_paths import real_paths

    assert any(str(path).endswith("/.top40v12-stage") for path in real_paths())
    assert any(str(path).endswith("/data/top40v12") for path in real_paths())


def test_production_outer_draws_and_seed_are_frozen():
    assert OuterPolicy().bootstrap_samples == 100_000
    assert OuterPolicy().bootstrap_seed == 20261103


def test_finalize_uses_actual_frozen_candidate_without_a_top_level_session_main(tmp_path):
    from crypto_trade.tournament.v12.coordinator import ResearchCoordinator
    from crypto_trade.tournament.v12.native_qualification import _host
    from crypto_trade.tournament.v12.recovery import finalize

    service = _host(tmp_path)
    service.preregister(
        "canary-01",
        dict(
            hypothesis="organizer null",
            falsifier="cash qualifies",
            robustness=[dict(parameter=k, relative=0.2) for k in "abcd"],
            ablations=[dict(parameter=k, value=False) for k in "ef"],
        ),
    )
    source = tmp_path / "cash.py"
    source.write_text(
        "from t12sdk import Book\nclass Cash:\n def decide(self,ctx): return Book(())\n"
        "def build_strategy(configuration): return Cash()\n"
    )
    result = service.evaluate("canary-01", source, dict(a=10, b=10, c=10, d=10, e=True, f=True))
    service.freeze("canary-01", result["identity"])
    before = service.ledger.status("canary-01")
    path = service.root / "sessions/canary-01.json"
    atomic_json(
        path,
        dict(
            team="canary-01",
            status="recovery_required",
            role="researcher",
            sessions=dict(researcher="original-thread"),
            message="post-freeze failure",
        ),
    )
    coordinator = object.__new__(ResearchCoordinator)
    coordinator.service = service
    coordinator._authorize = lambda spec: None
    state = finalize(coordinator, SimpleNamespace(team="canary-01", stage=tmp_path / "dead"))
    assert state["status"] == "withdrawn_inner" and state["main"] == result["identity"]
    after = service.ledger.status("canary-01")
    assert after["active_seconds"] == before["active_seconds"]
    assert after["configurations_used"] == before["configurations_used"]
    assert state["sessions"]["researcher"] == "original-thread"


@pytest.mark.parametrize("crash_point", [None, "database_stop", "clock_close"])
def test_running_host_crash_without_native_receipt_keeps_original_unknown_reservation(
    tmp_path, monkeypatch, crash_point
):
    from crypto_trade.tournament.v9.clock import BudgetClock
    from crypto_trade.tournament.v12.native_ledger import NativeLedger
    from crypto_trade.tournament.v12.recovery import recover

    now = [1790000010.0]
    core = ResearchLedger(
        tmp_path,
        limits=ResearchLimits(),
        binding=dict(release="r"),
        synthetic=True,
        now=lambda: now[0],
    )
    core.prepare_round("team-01", 1)
    core.start("team-01", 1, started_at=1790000000.0)
    core.reserve_inference("team-01", 1, "unknown", input_bound=100, maximum_output=50)
    root = tmp_path / "inner/rounds/1"
    sessions = root / "sessions"
    sessions.mkdir(parents=True)
    state = dict(
        team="team-01", status="running", message="original", sessions=dict(researcher="thread")
    )
    atomic_json(sessions / "team-01.json", state)
    log = root / "native/c.inference.jsonl"
    log.parent.mkdir()
    log.write_text(
        json.dumps(dict(event="request", id="unknown", scope=dict(thread_id="thread"))) + "\n"
    )
    clock_path = tmp_path / "native-clock.json"
    clock = BudgetClock(
        clock_path, team="team-01", round_id="research", budget_seconds=3600, policy=ENGINE_POLICY
    )
    clock.start_segment("original", 1790000000.0)
    clock.heartbeat(1790000005.0, stall_seconds=0)
    stage = tmp_path / "dead-stage"
    witness = tmp_path / "host-closures/team-01/1.json"
    atomic_json(
        witness,
        dict(
            schema="top40-v12-witnessed-host-closure-v1",
            release="r",
            stage=str(stage),
            session_sha256=digest(state),
            request_ids=["unknown"],
            processes_closed=True,
            usage_known=False,
            witness="synthetic host closure",
            stopped_at=1790000010.0,
        ),
    )
    service = SimpleNamespace(
        root=root,
        number=1,
        synthetic=True,
        ledger=NativeLedger(core, 1),
        organizer=SimpleNamespace(
            ledger=core,
            release=SimpleNamespace(identity="r"),
            _path=lambda *parts: tmp_path.joinpath(*parts),
        ),
    )
    credited = []
    from crypto_trade.tournament.v9.coordinator import _synchronize_clock_credit

    def credit(team, clock, segment):
        _synchronize_clock_credit(
            service.ledger, team, clock, segment, policy=ENGINE_POLICY, seconds=3600
        )
        credited.append(segment)

    coordinator = SimpleNamespace(
        service=service,
        budget_seconds=3600,
        policy=ENGINE_POLICY,
        _clock_path=lambda spec: clock_path,
        _credit=credit,
    )
    if crash_point == "database_stop":
        from crypto_trade.tournament.v12 import recovery

        witnessed_stop = recovery.witnessed_stop
        crashed = []

        def interrupted(*args):
            witnessed_stop(*args)
            if not crashed:
                crashed.append(True)
                raise RuntimeError("synthetic crash after database stop")

        monkeypatch.setattr(recovery, "witnessed_stop", interrupted)
        with pytest.raises(RuntimeError, match="after database stop"):
            recover(coordinator, SimpleNamespace(team="team-01", stage=stage))
    if crash_point == "clock_close":
        close = BudgetClock.recover
        crashed = []

        def interrupted_close(self, *args, **kwargs):
            result = close(self, *args, **kwargs)
            if not crashed:
                crashed.append(True)
                raise RuntimeError("synthetic crash after native clock close")
            return result

        monkeypatch.setattr(BudgetClock, "recover", interrupted_close)
        with pytest.raises(RuntimeError, match="after native clock close"):
            recover(coordinator, SimpleNamespace(team="team-01", stage=stage))
    recover(coordinator, SimpleNamespace(team="team-01", stage=stage))
    assert credited
    held = service.ledger.status("team-01")
    assert held["tokens_reserved_active"] == 0 and held["tokens_reserved"] == 150
    assert held["unknown_usage"]
    assert held["active_seconds"] == 5
    assert json.loads((sessions / "team-01.json").read_text())["sessions"] == state["sessions"]
    assert not list(root.rglob("session-receipts/*.json"))
    loaded = BudgetClock(
        clock_path, team="team-01", round_id="research", budget_seconds=3600, policy=ENGINE_POLICY
    )
    assert loaded.segments[-1].charged_s == 5 and loaded.segments[-1].credited_s == 5
