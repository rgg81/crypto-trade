import dataclasses
from types import SimpleNamespace

import pytest
from tests.tournament.v11.helpers import fixture_generation, prepared_file

from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v9.platform import participant_feedback
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v11.export import export_kit
from crypto_trade.tournament.v11.plan import Interval, Plan
from crypto_trade.tournament.v11.policy import ROOT, OuterPolicy, ResearchLimits
from crypto_trade.tournament.v11.release import load_release
from crypto_trade.tournament.v11.service import OrganizerService


@pytest.fixture
def case(tmp_path):
    generation = fixture_generation(tmp_path, start="2024-01-01", weeks=80, n_symbols=3)
    store = CausalStore.open(generation)
    plan = dataclasses.replace(
        Plan.default(data_sha256=store.id),
        training=Interval("2024-01-01T00:00:00Z", "2024-07-08T00:00:00Z"),
    )
    kit = tmp_path / "kit"
    export_kit(
        kit,
        python=ROOT / ".venv/bin/python",
        limits=ResearchLimits(),
        outer=OuterPolicy(bootstrap_samples=100),
        synthetic=True,
    )
    release = load_release(prepared_file(tmp_path, plan=plan, generation=generation, kit=kit))
    worker = WorkerSpec(ROOT / ".venv/bin/python", kit, "plain", cpus=(18,), sdk_package="t11sdk")
    organizer = OrganizerService(release, store=store, worker=worker)
    host = organizer.for_round(1)
    organizer.ledger.start("team-01", 1)
    source = tmp_path / "strategy.py"
    source.write_text(
        "from t11sdk import Book, Position\nclass Fixture:\n"
        "    def decide(self, ctx):\n"
        "        return Book((Position(ctx.universe[0].symbol, 0.1, 0.3),))\n"
        "def build_strategy(configuration):\n    return Fixture()\n"
    )
    configuration = dict(a=10, b=10, c=10, d=10, e=True, f=True)
    specification = dict(
        hypothesis="Organizer synthetic fixture mechanism",
        falsifier="Fixture loss",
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


def test_real_development_engine_freezes_and_reuses_exact_cross_round_results(case, monkeypatch):
    host, organizer = case.host, case.organizer
    host.preregister("team-01", case.specification)
    result = host.evaluate("team-01", case.source, case.configuration)
    assert set(result["scenarios"]) == {"1.0", "2.0"}
    feedback = participant_feedback(result)
    assert feedback["evidence_class"] == "research" and feedback["end_exclusive"]
    assert feedback["period"]["end"] == "2025-07-14T00:00:00Z"
    monkeypatch.setattr(
        "crypto_trade.tournament.v11.inner.run_coupled",
        lambda *a, **k: pytest.fail("exact cache repeated execution"),
    )
    assert host.evaluate("team-01", case.source, case.configuration) == result
    host.ledger.stop("team-01")
    host.freeze("team-01", result["identity"])
    organizer.ledger.close_round("team-01", 1)
    organizer.ledger.start("team-01", 2)
    second = organizer.for_round(2)
    second.preregister("team-01", case.specification)
    assert second.evaluate("team-01", case.source, case.configuration) == result
    assert second.ledger.status("team-01")["configurations_used"] == 1


@pytest.mark.parametrize(
    "training", [[], {"horizon_days": True}, {"horizon_days": 8}, {"refit_weeks": 0}]
)
def test_invalid_training_scope_is_refused_before_spending_a_ticket(case, training):
    case.host.preregister("team-01", case.specification)
    with pytest.raises(ValueError):
        case.host.evaluate("team-01", case.source, case.configuration | {"training": training})
    assert case.host.ledger.status("team-01")["configurations_used"] == 0


def test_evaluation_failure_retains_the_attempt_and_is_not_retried(case, monkeypatch):
    case.host.preregister("team-01", case.specification)
    attempts = []

    def fail(*a, **k):
        attempts.append(True)
        raise ValueError("organizer fixture failure")

    monkeypatch.setattr("crypto_trade.tournament.v11.inner.run_coupled", fail)
    with pytest.raises(RuntimeError, match="reconciliation"):
        case.host.evaluate("team-01", case.source, case.configuration)
    with pytest.raises(BudgetExceeded, match="reconciliation"):
        case.host.evaluate("team-01", case.source, case.configuration)
    assert len(attempts) == 1
