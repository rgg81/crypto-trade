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
from .policy import engine_policy
from .qualification import evaluate_numerical
from .runtime import ROOT, require_runtime
from .stress import fixture_stresses
from crypto_trade.tournament.v9.artifacts import digest


def fixture_design(data_identity, symbols=None):
    """Deliberately short synthetic-only thresholds; these never become production criteria."""
    design = draft_design()
    start = pd.Timestamp("2000-01-03", tz="UTC")

    def window(lo, hi):
        return dict(
            start=(start + pd.Timedelta(weeks=lo)).isoformat(),
            end=(start + pd.Timedelta(weeks=hi)).isoformat(),
        )

    design["calendar"] = dict(
        training=window(1, 8),
        development=window(9, 11),
        holdout=window(12, 14),
        catchup=window(15, 16),
        label_horizon_days=7,
        maturity_gap_days=7,
    )
    design["data"] = dict(
        identity=str(data_identity),
        market="generated-organizer-fixture",
        coverage=window(0, 16),
        evidence_class="synthetic",
        prior_exposure=[],
    )
    design["calibration"] = "a" * 64  # Synthetic calibration placeholder (non-zero)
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
        book_limits=dataclasses.asdict(BookLimits(min_stop=0.03, max_stop=0.18)),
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
        inference=dict(alpha=0.05, bootstrap_samples=300, block_days=3, seed=14),
        thresholds=dict(
            minimum_mean_lower_bound=0.0,
            minimum_sharpe_lower_bound=0.0,
            maximum_drawdown=0.15,
            maximum_worst_day_loss=0.1,
            minimum_active_hour_fraction=0.01,
            minimum_positive_fold_fraction=0.5,
            minimum_positive_fold_fraction_stress=0.5,
            maximum_annual_turnover=100.0,
            maximum_annual_fill_cost_fraction=1.0,
            maximum_symbol_gross_share=1.0,
            maximum_underwater_hours=100_000.0,
            # V64 structural gates: the fixture must carry the full THRESHOLDS set or validate_design
            # refuses it. Loose synthetic values; these never become production criteria.
            maximum_invalid_decision_share=0.01,
            minimum_effective_breadth=2.0,
            maximum_absolute_net_exposure=1.0,
            maximum_net_to_gross_ratio=1.0,
            maximum_market_beta=1.0,
        ),
        phase_gates=dict(
            development=dict(minimum_net_sharpe=0.0, require_inference=False),
            holdout=dict(minimum_net_sharpe=0.0, require_inference=True),
            catchup=dict(minimum_net_sharpe=None, require_inference=False),
        ),
        holdout_consistency=dict(
            block_weeks=1,
            blocks=2,
            minimum_block_net_return=-0.99,
            minimum_remainder_net_return=0.0,
        ),
        grouped_mean_inference=dict(
            alpha=0.05,
            method="fixed_chronological_group_mean_t_v1",
            minimum_mean_lower_bound=0.0,
        ),
        folds=[
            dict(
                id="fold-1",
                fit_start=window(1, 4)["start"],
                fit_end=window(1, 4)["end"],
                start=window(5, 6)["start"],
                end=window(5, 6)["end"],
            ),
            dict(
                id="fold-2",
                fit_start=window(1, 5)["start"],
                fit_end=window(1, 5)["end"],
                start=window(6, 7)["start"],
                end=window(6, 7)["end"],
            ),
        ],
        stresses=fixture_stresses(
            # Stresses must sit strictly inside the executed account period, which begins at
            # the first predeclared fold's start rather than at the training start.
            window(5, 6)["start"],
            window(10, 11)["end"],
            symbols or ["BTCUSDT", "ETHUSDT"],
        ),
    )
    design["evidence_policy"] = dict(
        schema="top40-v64-evidence-policy-v1",
        minimum_effects=dict(
            mean_net_return=2e-5,
            mean_downside_squared_return=5e-7,
            mean_concentration=0.01,
        ),
        maximum_relative_risk_difference=0.1,
        authorized_periods=[
            dict(stage="training", period=window(0, 8)),
            dict(stage="training", period=window(8, 9)),
            dict(stage="training", period=window(9, 10)),
            dict(stage="training", period=window(10, 11)),
        ],
        uncertainty=dict(
            method="stationary_paired_mean",
            samples=200,
            block_observations=3,
            alpha=0.1,
            seed=14,
        ),
        required_comparisons=["ablation", "simple", "negative"],
        cost_multipliers=[1.0, 2.0],
        support_policy=dict(
            method="pooled_chronological_training_oof",
            minimum_positive_fold_fraction=0.5,
        ),
        calibration="a" * 64,
    )
    design["research_budget"] = dict(
        rounds=5,
        active_seconds_per_team=27000,
        active_seconds_per_round=5400,
        evaluation_tickets_per_team=36,
        mandatory_diagnostic_tickets=5,
        request_input_token_bound=100000,
        request_output_token_bound=10000,
        aggregate_token_ceiling=None,
        dollar_cap=None,
    )
    design["regimes"] = dict(
        schema="top40-v64-regimes-v1",
        evaluation_scope=["development", "holdout", "catchup"],
        classification=dict(block_weeks=13, crash_drawdown=0.35, crash_return=-0.15, rally_gain=0.20),
        risk_budget=dict(
            beta_ceiling=0.5,
            net_ceiling=0.5,
            net_ratio_ceiling=0.5,
            rally_vol_capture_fraction=0.25,
            rally_min_raw_capture=0.08,
            rally_min_window_fraction=0.667,
            rally_max_loss=0.03,
            min_vol_footprint=0.05,
            crash_max_drawdown=0.15,
            crash_worst_day=0.05,
            crash_basket_margin=0.0,
            chop_alpha_tolerance=0.01,
            chop_max_loss=0.05,
            chop_crash_like_drawdown=0.15,
        ),
        frozen_at="2000-01-01T00:00:00Z",
        frozen_by="synthetic",
        calibration="synthetic fixture regime split",
    )
    design["generalization"]["frozen_at"] = "2000-01-01T00:00:00Z"
    design["generalization"]["frozen_by"] = "synthetic"
    return design


def rehearse(out, *, phase="development"):
    """Run a complete synthetic rehearsal through the V64 pipeline."""
    require_runtime()
    from .design import validate_design

    out = private_root(out, synthetic=True)
    if out.exists():
        raise ValueError("synthetic rehearsal requires a fresh private root")
    out.mkdir(parents=True, mode=0o700)

    # Generate fixture store
    store_path = make_fixture_store(out / "store", n_symbols=10, weeks=16, start="2000-01-03")
    from crypto_trade.tournament.v9.store import CausalStore
    store = CausalStore.open(store_path)
    data_identity = store.id
    symbols = list(store.symbols)[:2]  # Use first 2 symbols for stresses

    # Build synthetic design
    design = fixture_design(data_identity, symbols)
    design = validate_design(design)
    design["generalization"]["frozen_at"] = "2000-01-01T00:00:00Z"
    design["generalization"]["frozen_by"] = "synthetic"
    design["state"] = "frozen"  # Required for evaluate_numerical

    # Export synthetic kit
    kit_identity = export_kit(out / "kit", design=design, synthetic=True)

    # Build worker
    worker_config = dict(
        lookback_hours=24,
        max_positions=5,
    )
    import hashlib, json
    # Compute identity from config WITHOUT the __identity__ key
    worker_config["__identity__"] = hashlib.sha256(json.dumps({k: v for k, v in worker_config.items() if k != "__identity__"}, sort_keys=True).encode()).hexdigest()
    worker = WorkerSpec(
        python=ROOT / ".venv/bin/python",
        sdk_parent=out / "kit",
        sandbox="bwrap",
        cpus=tuple(design["runtime"]["cpu_ids"]),
        sdk_package="t62sdk",
        configuration=worker_config,
    )

    # Run numerical evaluation for the phase
    strategy_dir = out / "strategy"
    strategy_dir.mkdir(parents=True, mode=0o700)
    source = strategy_dir / "strategy.py"
    source.write_text("""def build_strategy(configuration):
    class Strategy:
        def decide(self, ctx):
            return []
        def fit(self, training):
            pass
    return Strategy()
""")

    evaluate_numerical(
        source,
        store,
        design=design,
        worker=worker,
        root=out / "numerical" / phase,
        configuration=worker.configuration,
        classification="synthetic",
        phase=phase,
        policy=engine_policy(design),
    )

    return dict(
        schema="top40-v64-synthetic-rehearsal-v1",
        store=data_identity,
        kit=kit_identity,
        design=digest(design),
        phase=phase,
        classification="synthetic",
    )