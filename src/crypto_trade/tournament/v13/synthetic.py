"""Organizer-only generated rehearsal; no fixture is a participant starting strategy."""

from __future__ import annotations

import dataclasses

import pandas as pd

from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.policy import BookLimits, StrategyRuntime, UniverseRule
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store

from .design import draft_design
from .export import export_kit
from .paths import private_root
from .qualification import evaluate_numerical
from .runtime import ROOT, require_runtime
from .stress import fixture_stresses


def fixture_design(data_identity):
    """Deliberately short synthetic-only thresholds; these never become production criteria."""
    design = draft_design()
    start = pd.Timestamp("2000-01-03", tz="UTC")

    def window(lo, hi):
        return dict(
            start=(start + pd.Timedelta(weeks=lo)).isoformat(),
            end=(start + pd.Timedelta(weeks=hi)).isoformat(),
        )

    design["calendar"] = dict(
        training=window(0, 8),
        development=window(9, 11),
        holdout=window(12, 14),
        catchup=window(15, 16),
        label_horizon_days=7,
        maturity_gap_days=7,
    )
    design["data"] = dict(
        identity=data_identity,
        market="generated-organizer-fixture",
        coverage=window(0, 16),
        evidence_class="synthetic",
        prior_exposure=[],
    )
    config = EngineConfig(
        fee_bps=2.0,
        slippage_bps=3.0,
        stop_extra_bps=4.0,
        delisting_extra_bps=5.0,
        participation=0.001,
        participation_lookback_hours=24,
        dust_fraction=1e-9,
        initial_equity=100_000.0,
        no_notice_lookback_days=7,
        execution_delay_hours=3,
    )
    design["execution"] = dict(
        engine_abi="retained-top40-v9-coupled-v1",
        engine_config=dataclasses.asdict(config),
        governor_drawdown=0.15,
        book_limits=dataclasses.asdict(BookLimits()),
        strategy_runtime=dataclasses.asdict(StrategyRuntime()),
        universe_rule=dataclasses.asdict(
            UniverseRule(
                trailing_days=7,
                minimum_history_days=7,
                persistence_window_weeks=1,
                persistence_minimum_weeks=1,
            )
        ),
        native_cli_version="0.0.0-synthetic",
        cost_multipliers=[1.0, 2.0],
        refit_weeks=1,
    )
    design["evaluation"] = dict(
        inference=dict(alpha=0.1, bootstrap_samples=200, block_days=3, seed=13),
        thresholds=dict(
            minimum_mean_lower_bound=0.0,
            minimum_sharpe_lower_bound=0.0,
            maximum_drawdown=0.15,
            maximum_worst_day_loss=0.1,
            minimum_active_hour_fraction=0.01,
            minimum_positive_fold_fraction=0.5,
            maximum_annual_turnover=100.0,
            maximum_annual_fill_cost_fraction=1.0,
            maximum_symbol_gross_share=1.0,
            maximum_underwater_hours=100_000.0,
        ),
        phase_gates=dict(
            development=dict(minimum_net_sharpe=0.0, require_inference=False),
            holdout=dict(minimum_net_sharpe=0.0, require_inference=True),
            catchup=dict(minimum_net_sharpe=None, require_inference=False),
        ),
        holdout_consistency=dict(
            block_weeks=1,
            blocks=2,
            minimum_block_net_return=-0.1,
            minimum_remainder_net_return=0.0,
        ),
        grouped_mean_inference=dict(
            method="fixed_chronological_group_mean_t_v1", alpha=0.1, minimum_mean_lower_bound=0.0
        ),
        folds=[
            dict(
                id=f"fold-{i}",
                fit_start=window(0, 1)["start"],
                fit_end=window(0, lo - 1)["end"],
                **window(lo, hi),
            )
            for i, (lo, hi) in enumerate(((3, 5), (5, 7)), 1)
        ],
        stresses=fixture_stresses(
            start + pd.Timedelta(weeks=3), start + pd.Timedelta(weeks=11), ["BTCUSDT", "ETHUSDT"]
        ),
    )
    return design


def rehearse(root, *, phase="catchup"):
    require_runtime()
    root = private_root(root, synthetic=True)
    if root.exists():
        raise ValueError("synthetic qualification requires a fresh dedicated directory")
    root.mkdir(parents=True, mode=0o700)
    generation = make_fixture_store(
        root / "generated", start="2000-01-03", weeks=16, n_symbols=3, seed=13
    )
    store = CausalStore.open(generation)
    design = fixture_design(store.id)
    kit = root / "kit"
    export_kit(kit, design=design, synthetic=True)
    source = root / "source/strategy.py"
    source.parent.mkdir()
    source.write_text(
        "from t13sdk import Book, Position\n"
        "class OrganizerFixture:\n"
        " def decide(self, ctx):\n"
        "  members = ctx.universe\n"
        "  return Book(()) if not members else Book((Position(members[0].symbol, .1, .2),))\n"
        "def build_strategy(configuration): return OrganizerFixture()\n"
    )
    worker = WorkerSpec(
        ROOT / ".venv/bin/python", kit, "plain", cpus=(18,), configuration={}, sdk_package="t13sdk"
    )
    report = evaluate_numerical(
        source,
        store,
        design=design,
        worker=worker,
        root=root / "numerical",
        configuration={},
        classification="synthetic",
        phase=phase,
    )
    return dict(
        schema="top40-v13-synthetic-qualification-v1",
        classification="synthetic",
        real_coupled_engine_executed=True,
        report=str(root / "numerical/report.json"),
        report_identity=report["identity"],
        numerical_status=report["numerical_status"],
        continuous_accounts=report["continuous_accounts"],
        readiness_evidence=False,
        participant_runtime_qualified=False,
        research_authorized=False,
        launch_authority=False,
        remaining=[
            "frozen calibrated V13 criteria",
            "mandatory market/fault stress executors",
            "blind participant kit/jail/native admission",
            "actual data and paper route qualification",
        ],
    )
