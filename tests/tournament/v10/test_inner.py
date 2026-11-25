import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.tournament.v10.test_execution_layer import prepared_file

from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.ipc_mailbox import MailboxEndpoint, prepare_mailbox
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v10.export import export_kit
from crypto_trade.tournament.v10.inner import Dispatcher
from crypto_trade.tournament.v10.policy import OuterPolicy, ResearchLimits
from crypto_trade.tournament.v10.release import load_release
from crypto_trade.tournament.v10.service import OrganizerService


@pytest.fixture
def case(tmp_path, proposal):
    generated = make_fixture_store(tmp_path / "fixture", start="2019-01-07", weeks=72, n_symbols=3)
    generation = tmp_path / "generation" / generated.name
    shutil.copytree(generated, generation)
    store = CausalStore.open(generation)
    proposal["data_sha256"] = store.id
    kit = tmp_path / "kit"
    python = Path.cwd() / ".venv/bin/python"
    export_kit(
        kit,
        python=python,
        limits=ResearchLimits(rounds=2),
        outer=OuterPolicy(14, 0.1, 0.0, bootstrap_samples=100),
        synthetic=True,
    )
    release = load_release(prepared_file(tmp_path, proposal, generation=generation, kit=kit))
    worker = WorkerSpec(python, kit, "plain", cpus=(18,), sdk_package="t10sdk")
    organizer = OrganizerService(release, store=store, worker=worker)
    host = organizer.for_round(1)
    organizer.ledger.start("team-01", 1)
    source = tmp_path / "strategy.py"
    source.write_text(
        "from t10sdk import Book, Position\nclass Fixture:\n"
        "    def decide(self, ctx):\n"
        "        if not ctx.universe:\n            return Book()\n"
        "        return Book((Position(ctx.universe[0].symbol, 0.1, 0.3),))\n"
        "def build_strategy(configuration):\n    return Fixture()\n"
    )
    configuration = dict(a=10, b=10, c=10, d=10, e=True, f=True)
    specification = dict(
        hypothesis="Organizer fixture mechanism",
        falsifier="Organizer fixture loss",
        robustness=[dict(parameter=k, relative=0.2) for k in "abcd"],
        ablations=[dict(parameter=k, value=False) for k in "ef"],
    )
    return SimpleNamespace(
        organizer=organizer,
        host=host,
        source=source,
        configuration=configuration,
        specification=specification,
    )


def test_inner_feedback_freeze_and_cross_round_exact_cache(case, monkeypatch):
    host, organizer = case.host, case.organizer
    with pytest.raises(BudgetExceeded, match="preregister"):
        host.evaluate("team-01", case.source, case.configuration)
    assert host.preregister("team-01", case.specification)["preregistered"]
    changed = case.specification | dict(hypothesis="changed")
    with pytest.raises(ValueError, match="immutable"):
        host.preregister("team-01", changed)
    result = host.evaluate("team-01", case.source, case.configuration)
    assert set(result["scenarios"]) == {"1.0", "2.0"}
    assert result["classification"] == "synthetic" and not result["readiness_evidence"]
    assert all(result["scenarios"][cost]["book_identity"] for cost in result["scenarios"])
    assert len(result["artifacts"]) == 7
    import crypto_trade.tournament.v10.inner as module

    monkeypatch.setattr(
        module, "run_coupled", lambda *a, **kw: pytest.fail("exact cache reran engine")
    )
    assert host.evaluate("team-01", case.source, case.configuration) == result
    with pytest.raises(BudgetExceeded, match="precede"):
        host.preregister("team-01", case.specification)
    snapshot = Path(result["artifacts"][0]["path"])
    original_source = snapshot.read_bytes()
    snapshot.chmod(0o600)
    snapshot.write_bytes(original_source + b"\n# changed\n")
    with pytest.raises(ValueError, match="digest changed"):
        host.freeze("team-01", result["identity"])
    assert host.ledger.status("team-01")["main"] is None
    assert host.ledger.status("team-01")["configurations_used"] == 1
    snapshot.write_bytes(original_source)
    snapshot.chmod(0o444)
    # A completed result can freeze after the actor stopped, without spending another ticket.
    host.ledger.stop("team-01")
    assert host.freeze("team-01", result["identity"])["frozen"]
    assert host.ledger.status("team-01")["configurations_used"] == 1
    organizer.ledger.close_round("team-01", 1)
    organizer.ledger.start("team-01", 2)
    second = organizer.for_round(2)
    assert not second.ledger.status("team-01")["preregistered"]
    second.preregister("team-01", case.specification)
    assert second.evaluate("team-01", case.source, case.configuration) == result
    assert second.ledger.status("team-01")["configurations_used"] == 2
    artifact = Path(result["artifacts"][1]["path"])
    artifact.write_text("changed")
    with pytest.raises(ValueError, match="digest changed"):
        second.evaluate("team-01", case.source, case.configuration)


@pytest.mark.parametrize("action", ["burst", "stop", "deadline"])
def test_hourly_budget_polling_is_bounded_and_final_feedback_rechecks_authority(
    case, monkeypatch, action
):
    from crypto_trade.tournament.v9.broker import _CANCEL_CHECK
    from crypto_trade.tournament.v10 import inner

    case.host.preregister("team-01", case.specification)
    clock, observations, runs = [0.0], [], []
    monkeypatch.setattr(inner, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    original_research = case.organizer.ledger._research
    original_run = inner.run_coupled

    def observe(*args):
        observations.append(True)
        return original_research(*args)

    def run(*args, **kwargs):
        before = len(observations)
        check = _CANCEL_CHECK.get()
        for _ in range(1000):
            check()
        assert len(observations) == before
        if action == "deadline":
            clock[0] = 10000
            check()
        result = original_run(*args, **kwargs)
        runs.append(result)
        if action == "stop" and len(runs) == 2:
            case.host.ledger.stop("team-01")
        return result

    monkeypatch.setattr(case.organizer.ledger, "_research", observe)
    monkeypatch.setattr(inner, "run_coupled", run)
    if action == "burst":
        result = case.host.evaluate("team-01", case.source, case.configuration)
        assert len(result["scenarios"]) == 2
    else:
        with pytest.raises(BudgetExceeded):
            case.host.evaluate("team-01", case.source, case.configuration)
        assert not list((case.organizer.root / "inner/results").glob("*.json"))
        with case.organizer.ledger.transaction() as db:
            assert db.execute("SELECT status FROM tickets").fetchone()[0] == "failed"


def test_failed_inner_evaluation_is_spent_and_never_automatically_retried(case, monkeypatch):
    case.host.preregister("team-01", case.specification)
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(1)
        raise ValueError("organizer-only private failure")

    monkeypatch.setattr("crypto_trade.tournament.v10.inner.run_coupled", fail)
    with pytest.raises(RuntimeError, match="organizer reconciliation"):
        case.host.evaluate("team-01", case.source, case.configuration)
    with pytest.raises(BudgetExceeded, match="explicit recovery"):
        case.host.evaluate("team-01", case.source, case.configuration)
    assert attempts == [1]
    with case.organizer.ledger.transaction() as db:
        assert db.execute("SELECT status FROM tickets").fetchone()[0] == "failed"
    failure = next((case.organizer.root / "inner/failures").glob("*.json"))
    assert json.loads(failure.read_text())["performance_reported"] is False


def test_dispatcher_uses_t10_validation_and_keeps_synthetic_details_private(
    case, monkeypatch, tmp_path
):
    case.host.validation_data = object()
    monkeypatch.setattr(
        "crypto_trade.tournament.v9.validation.check",
        lambda *a, **kw: dict(
            interface_check="passed",
            detail="PRIVATE-SYNTHETIC-VALUES",
            performance_ticket_spent=False,
            market_performance_exposed=False,
        ),
    )
    dispatcher = Dispatcher(case.host, "team-01")
    response = dispatcher.dispatch(
        (json.dumps(dict(operation="validate", source=case.source.read_text())) + "\n").encode()
    )
    assert response["ok"] and response["result"]["interface_check"] == "passed"
    assert "PRIVATE" not in json.dumps(response)
    assert case.host.ledger.status("team-01")["configurations_used"] == 0
    root = tmp_path / "stages"
    stage = root / ("a" * 48)
    stage.mkdir(parents=True, mode=0o700)
    (stage / "lane").mkdir(mode=0o700)
    endpoint = prepare_mailbox(stage, stage_root=root, namespace="t10")
    server = case.host.mailbox(endpoint, "team-01")
    assert isinstance(server.dispatcher, Dispatcher)
    server.start()
    server.stop()
    with pytest.raises(ValueError, match="namespace"):
        case.host.mailbox(MailboxEndpoint(stage), "team-01")


def test_source_rejection_is_counted_without_executing_or_exposing_performance(case, monkeypatch):
    case.host.preregister("team-01", case.specification)
    monkeypatch.setattr(
        "crypto_trade.tournament.v10.inner.run_coupled",
        lambda *a, **kw: pytest.fail("rejected source reached engine"),
    )
    message = dict(
        operation="evaluate", source="import os\n", kind="main", configuration=case.configuration
    )
    response = Dispatcher(case.host, "team-01").dispatch((json.dumps(message) + "\n").encode())
    assert response["ok"] and response["result"]["status"] == "ineligible"
    assert "scenarios" not in response["result"]
    with case.organizer.ledger.transaction() as db:
        assert db.execute("SELECT status FROM tickets").fetchone()[0] == "rejected"
    assert case.host.ledger.status("team-01")["configurations_used"] == 1


def test_stopping_research_prevents_second_cost_run_and_partial_feedback(case, monkeypatch):
    import crypto_trade.tournament.v10.inner as module

    case.host.preregister("team-01", case.specification)
    original, costs = module.run_coupled, []

    def stopped(*args, **kwargs):
        costs.append(kwargs["cost_multiplier"])
        result = original(*args, **kwargs)
        case.host.ledger.stop("team-01")
        return result

    monkeypatch.setattr(module, "run_coupled", stopped)
    with pytest.raises(BudgetExceeded):
        case.host.evaluate("team-01", case.source, case.configuration)
    assert costs == [1.0]
    assert not (case.organizer.root / "inner/results").exists()
    with case.organizer.ledger.transaction() as db:
        assert db.execute("SELECT status FROM tickets").fetchone()[0] == "failed"
