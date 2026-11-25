import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v11.helpers import prepared_file

from crypto_trade.tournament.v9.metrics import cagr, sharpe
from crypto_trade.tournament.v9.qualification import Scenario
from crypto_trade.tournament.v11.plan import Plan
from crypto_trade.tournament.v11.policy import OuterPolicy
from crypto_trade.tournament.v11.qualification import qualify_outer
from crypto_trade.tournament.v11.release import load_release
from crypto_trade.tournament.v11.reporting import paper_returns, performance
from crypto_trade.tournament.v11.service import OrganizerService


@pytest.mark.parametrize(
    "cost,field,value",
    [
        (1.0, "turnover", 12.01),
        (2.0, "turnover", 12.01),
        (1.0, "cost_drag", 0.03001),
        (2.0, "cost_drag", 0.06001),
    ],
)
def test_catchup_economic_cap_breaches_remove_eligibility(cost, field, value):
    import dataclasses

    from crypto_trade.tournament.v11.service import catchup_decision

    scenario = Scenario(0.1, 0.1, 0.01, 12, 0.03, 1, 0.01)
    paths = {1.0: scenario, 2.0: dataclasses.replace(scenario, cost_drag=0.06)}
    assert catchup_decision(paths)["status"] == "eligible_for_paper_selection"
    paths[cost] = dataclasses.replace(paths[cost], **{field: value})
    result = catchup_decision(paths)
    assert result["status"] == "removed" and result["failures"]
    paths = {1.0: dataclasses.replace(scenario, growth=-0.01), 2.0: scenario}
    assert catchup_decision(paths) == dict(status="promotion_paused", failures=[])


def test_historical_inventory_is_valid_but_never_native_readiness(tmp_path):
    release = load_release(prepared_file(tmp_path))
    assert release.evaluation_mode == "historical_screening_then_forward"
    assert not release.status()["ready"]
    assert not (tmp_path / "state").exists()
    assert release.plan.holdout.bounds[1] < pd.Timestamp.now(tz="UTC")


def qualify(values, *, candidates=8):
    plan = Plan.default()
    index = pd.date_range(*plan.holdout.bounds, inclusive="left", freq="D", unit="us")
    daily = pd.Series(values, index=index, dtype=float)
    scenario = Scenario(
        float(np.expm1(np.log1p(daily).sum())), cagr(daily), 0.01, 1.0, 0.001, sharpe(daily), 0.0
    )
    return qualify_outer(
        plan,
        OuterPolicy(bootstrap_samples=100),
        team="team-01",
        source_sha256="a" * 64,
        scenarios={1.0: scenario, 2.0: scenario},
        daily={1.0: daily, 2.0: daily},
        candidates=candidates,
        integrity_ok=True,
        provenance_ok=True,
    )


def test_holdout_requires_evidence_beyond_the_best_quarter_and_keeps_denominator():
    good = qualify([0.001] * 364)
    assert good["status"] == "outer_selection_pass"
    assert good["alpha"] == 0.01 / 8
    assert not good["cross_edition_independent"]
    concentrated = qualify([0.01] * 91 + [-0.0001] * 273)
    assert concentrated["status"] == "ineligible"
    assert "2x:leave_best_block_out" in concentrated["failures"]
    with pytest.raises(ValueError, match="eight"):
        qualify([0.001] * 364, candidates=3)


def test_best_qualified_round_is_selected_before_holdout_and_field_is_immutable(tmp_path):
    root = tmp_path / "state"
    root.mkdir()
    entries = [dict(team="team-01", round=n, identity=str(n), result_sha256=str(n)) for n in (1, 2)]
    closed = []
    service = object.__new__(OrganizerService)
    service.release = SimpleNamespace(
        identity="release",
        limits=SimpleNamespace(rounds=2),
        synthetic=True,
        roster=SimpleNamespace(require_complete=lambda: None),
    )
    service.root = root
    service._current = lambda: None
    service.ledger = SimpleNamespace(
        freeze_research=lambda: closed.append(True),
        frozen_candidates=lambda: entries,
        teams=tuple(f"team-{n:02}" for n in range(1, 9)),
    )
    service._candidate = lambda team, number: dict(
        identity=str(number), inner_result_sha256=str(number), source_sha256=str(number)
    )

    def round_service(number):
        folder = root / "rounds" / str(number)
        path = folder / "frozen/team-01" / str(number) / "checks.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
        return SimpleNamespace(
            root=folder,
            freeze_and_check=lambda *a: {"eligible_for_outer": number == 1},
            result=lambda *a: {"qualification": {"score": 1.0, "drawdown": 0.01}},
        )

    service.for_round = round_service
    field = service.freeze_batch()
    assert field["entries"][0]["round"] == 1
    assert field["candidates"] == 8 and len(field["entries"]) == 8
    assert not field["entries"][1]["eligible_for_outer"]
    service.for_round = lambda *a: pytest.fail("selection reopened after freeze")
    assert service.freeze_batch() == field
    with pytest.raises(ValueError, match="development-selected"):
        service._entry("team-01", 2)
    path = root / "outer-batch.json"
    changed = json.loads(path.read_text())
    changed["entries"][0]["round"] = 2
    path.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="field changed"):
        service.freeze_batch()


def test_weekly_reports_mark_partial_weeks_and_preserve_actual_period():
    index = pd.date_range("2026-10-28", periods=5, tz="UTC")
    daily = pd.Series([0.001] * 5, index=index)
    report = performance(
        daily,
        start="2026-10-28T00:00:00Z",
        end="2026-11-02T00:00:00Z",
        cost=2.0,
        evidence_class="forward_paper",
    )
    assert len(report["weekly"]) == 1 and report["weekly"][0]["partial_week"]
    assert report["period"]["end"] == "2026-11-02T00:00:00+00:00"
    assert report["cost_scenario"] == 2.0
    with pytest.raises(ValueError, match="complete"):
        performance(
            daily.iloc[1:],
            start="2026-10-28T00:00:00Z",
            end="2026-11-02T00:00:00Z",
            cost=2.0,
            evidence_class="forward_paper",
        )
    with pytest.raises(ValueError, match="evidence class"):
        performance(
            daily,
            start="2026-10-28T00:00:00Z",
            end="2026-11-02T00:00:00Z",
            cost=2.0,
            evidence_class="combined_backtest_and_live",
        )


def test_paper_partial_day_return_uses_every_hour_and_compounds_to_actual_equity():
    start = pd.Timestamp("2026-11-02T00:00:00Z")
    index = pd.date_range(start + pd.Timedelta(hours=1), periods=28, freq="h", unit="us")
    hourly = pd.Series(np.linspace(100, 128, 29)[1:], index=index)
    daily = paper_returns(hourly, start=start, end=index[-1], initial_equity=100)
    assert daily.tolist() == pytest.approx([0.24, 128 / 124 - 1])
    report = performance(
        daily, start=start, end=index[-1], cost=1.0, evidence_class="forward_paper"
    )
    assert report["return_fraction"] == pytest.approx(0.28)
    assert report["weekly"][0]["partial_week"]
    with pytest.raises(ValueError, match="complete positive hourly"):
        paper_returns(hourly.iloc[1:], start=start, end=index[-1], initial_equity=100)


@pytest.mark.parametrize("corrupt_prefix", [False, True])
def test_real_historical_replay_continues_through_catchup_and_refuses_changed_prefix(
    tmp_path, monkeypatch, corrupt_prefix
):
    import dataclasses
    import hashlib
    from pathlib import Path

    from tests.tournament.v11.helpers import fixture_generation

    from crypto_trade.tournament.v9.artifacts import digest
    from crypto_trade.tournament.v9.broker import WorkerSpec
    from crypto_trade.tournament.v9.budgets import BudgetExceeded
    from crypto_trade.tournament.v9.store import CausalStore
    from crypto_trade.tournament.v11 import benchmarks
    from crypto_trade.tournament.v11.export import export_kit
    from crypto_trade.tournament.v11.plan import Interval
    from crypto_trade.tournament.v11.policy import ROOT, ResearchLimits
    from crypto_trade.tournament.v11.service import file_entry

    generation = fixture_generation(tmp_path, start="2024-01-01", weeks=148, n_symbols=3)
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
    service = OrganizerService(
        release,
        store=store,
        worker=WorkerSpec(
            ROOT / ".venv/bin/python", kit, "bwrap", cpus=(18,), sdk_package="t11sdk"
        ),
    )
    source = service.root / "bundles/organizer-fixture/strategy.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        "from t11sdk import Book\nclass Cash:\n def decide(self, ctx): return Book(())\n"
        "def build_strategy(configuration): return Cash()\n"
    )
    candidate = dict(
        identity="fixture",
        bundle="organizer-fixture",
        configuration={},
        source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
    )
    checks = tmp_path / "checks.json"
    checks.write_text("{}")
    entries = [
        dict(
            team="team-01",
            round=1,
            identity="fixture",
            eligible_for_outer=True,
            inner_checks=file_entry(checks),
        )
    ]
    entries.extend(
        dict(
            team=f"team-{n:02}",
            round=2,
            identity=None,
            eligible_for_outer=False,
            failures=["no_qualified_candidate"],
        )
        for n in range(2, 9)
    )
    batch = dict(identity="synthetic-field", entries=entries, candidates=8)
    monkeypatch.setattr(service, "freeze_batch", lambda: batch)
    monkeypatch.setattr(service, "_candidate", lambda *a: candidate)
    monkeypatch.setattr(
        "crypto_trade.tournament.v11.service.qualify_outer",
        lambda *a, **k: dict(status="outer_selection_pass"),
    )
    monkeypatch.setattr(benchmarks, "references", lambda *a, **k: {})
    first = service.evaluate_outer("team-01", 1)
    with pytest.raises(BudgetExceeded, match="entire holdout field"):
        service.evaluate_catchup("team-01", 1)
    for entry in entries[1:]:
        service.evaluate_outer(entry["team"], entry["round"])
    replay = service._replay

    def continuation(*args, **kwargs):
        scenarios, daily, paths = replay(*args, **kwargs)
        if corrupt_prefix:
            entry = paths["1.0"]["hourly"]
            frame = pd.read_csv(entry["path"], index_col=0)
            frame.iloc[0, 0] += 1
            frame.to_csv(entry["path"])
            entry.update(file_entry(Path(entry["path"])))
        return scenarios, daily, paths

    monkeypatch.setattr(service, "_replay", continuation)
    if corrupt_prefix:
        with pytest.raises(ValueError, match="committed historical prefix"):
            service.evaluate_catchup("team-01", 1)
        incident = json.loads((service.root / "catchup-results/team-01-round-1.json").read_text())
        assert incident["status"] == "organizer_incident"
        with pytest.raises(BudgetExceeded, match="explicit reconciliation"):
            service.evaluate_catchup("team-01", 1)
    else:
        result = service.evaluate_catchup("team-01", 1)
        assert result["continuous_prefix_verified"]
        assert result["period"] == dataclasses.asdict(plan.catchup)
        assert result["gap_growth"] == {"1.0": 0, "2.0": 0}
        assert service.evaluate_catchup("team-01", 1) == result
        assert first["result_identity"] == digest(
            {k: v for k, v in first.items() if k != "result_identity"}
        )
