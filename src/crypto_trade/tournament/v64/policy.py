"""V14 runtime composition. Older scoring/calendars never determine V14 eligibility."""

from __future__ import annotations

import dataclasses

from crypto_trade.tournament.v9.policy import POLICY as RETAINED_PROTOCOL
from crypto_trade.tournament.v9.policy import BookLimits, StrategyRuntime, UniverseRule

from .design import validate_design


def engine_policy(design, *, team=None):
    """Compose explicitly frozen execution quantities with the retained numerical protocol ABI."""
    design = validate_design(design)
    if design["execution"] is None:
        raise ValueError("V14 execution policy has not been specified")
    execution = design["execution"]
    budget = design["research_budget"]
    assignments = design["roster"]["assignments"]
    assignment = (
        next((item for item in assignments if item["team"] == team), None)
        if team
        else assignments[0]
    )
    if assignment is None:
        raise ValueError("unknown frozen V14 team")
    if (
        assignment["transport"] not in ("codex", "agy", "hermes")
        or assignment["provider"] not in ("nvidia", "deepseek", "alibaba", "antigravity")
    ):
        raise ValueError(
            "this V64 runtime implements the native NVIDIA, DeepSeek, Alibaba, Antigravity and "
            "Hermes-CLI transports only; no substitution"
        )
    if assignment["provider"] in ("alibaba", "antigravity"):
        # V64 pins explicit model families. The assignment must name one of them exactly, so a
        # typo cannot silently fall back to a default model and quietly change the experiment.
        from . import models as model_families

        model_families.for_model(assignment["model"])
    runtime = StrategyRuntime(**execution["strategy_runtime"])
    for name in (
        "max_lookback_hours",
        "max_lookback_days",
        "max_lookback_weeks",
        "notices_window_weeks",
    ):
        if getattr(runtime, name) != getattr(RETAINED_PROTOCOL.runtime, name):
            raise ValueError("retained data ABI requires explicit unchanged lookback bounds")
    config = execution["engine_config"]
    return dataclasses.replace(
        RETAINED_PROTOCOL,
        edition="top40-v64",
        teams=tuple(item["team"] for item in assignments),
        limits=BookLimits(**execution["book_limits"]),
        runtime=runtime,
        universe=UniverseRule(**execution["universe_rule"]),
        costs=dataclasses.replace(
            RETAINED_PROTOCOL.costs,
            **{
                name: value
                for name, value in config.items()
                if name in dataclasses.asdict(RETAINED_PROTOCOL.costs)
            },
            cost_multipliers=tuple(execution["cost_multipliers"]),
        ),
        lifecycle=dataclasses.replace(
            RETAINED_PROTOCOL.lifecycle,
            no_notice_lookback_days=config["no_notice_lookback_days"],
            execution_delay_hours=config["execution_delay_hours"],
        ),
        evidence=dataclasses.replace(
            RETAINED_PROTOCOL.evidence,
            governor_drawdown=execution["governor_drawdown"],
            input_output_tokens=None,
            experiment_limit=budget["evaluation_tickets_per_team"],
        ),
        budget=dataclasses.replace(
            RETAINED_PROTOCOL.budget,
            rounds=budget["rounds"],
            research_hours_per_round=budget["active_seconds_per_round"] / 3600,
            concurrency=1,
        ),
        agents=dataclasses.replace(
            RETAINED_PROTOCOL.agents,
            model=assignment["model"],
            researcher_effort=assignment["reasoning_effort"],
            engineer_effort="max",
            organizer_effort="max",
            cli_version=execution["native_cli_version"],
            tool_inventory_sha256="",
        ),
        host=dataclasses.replace(
            RETAINED_PROTOCOL.host,
            # CPU identity comes from the frozen design (V64 organizer core = runtime.cpu_ids),
            # never from a forked literal: V62's CPU15 bled through the fork and broke every
            # tool that runs pinned to the edition's own core.
            organizer_cpus=tuple(design["runtime"]["cpu_ids"]),
            organizer_max_cpus=1,
            team_cpu_sets=(tuple(design["runtime"]["cpu_ids"]),),
            team_memory_max=f"{execution['strategy_runtime']['max_memory_mb']}M",
            team_cpu_quota="100%",
        ),
    )


def public_rules(design):
    design = validate_design(design)
    if design["execution"] is None or design["evaluation"] is None or design["calendar"] is None:
        raise ValueError("public rules require explicit execution, training and evaluation design")
    return dict(
        schema="top40-v64-public-rules-v1",
        edition="top40-v64",
        objective=design["objective"],
        original_field_denominator=design["roster"]["field_denominator"],
        runtime=design["runtime"],
        research_budget=design["research_budget"],
        training=design["calendar"]["training"],
        label_horizon_days=design["calendar"]["label_horizon_days"],
        maturity_gap_days=design["calendar"]["maturity_gap_days"],
        execution=design["execution"],
        inference=design["evaluation"]["inference"],
        thresholds=design["evaluation"]["thresholds"],
        phase_gates=design["evaluation"]["phase_gates"],
        holdout_consistency=design["evaluation"]["holdout_consistency"],
        grouped_mean_inference=design["evaluation"]["grouped_mean_inference"],
        chronological_training_folds=design["evaluation"]["folds"],
        required_stress_families=sorted(
            {item["family"] for item in design["evaluation"]["stresses"]}
        ),
        evidence_policy=design["evidence_policy"],
        # V64: ranking criteria below the hard floors are published with the floors. Teams may be
        # ranked apart on continuous rally credit even though the rally floor itself stays hard.
        generalization_public=dict(
            decay_weight=design["generalization"].get("decay_weight"),
            rally_participation={
                k: design["generalization"]["rally_participation"][k]
                for k in ("minimum_capture_rate", "minimum_basket_upside", "cost_multiplier", "score_weight")
                if k in (design["generalization"].get("rally_participation") or {})
            },
            stage2_ensemble={
                k: design["generalization"]["stage2_ensemble"][k]
                for k in (
                    "min_families",
                    "max_pairwise_is_corr",
                    "one_per_family",
                    "allow_family_shortfall_composite",
                    "weighting",
                )
                if k in (design["generalization"].get("stage2_ensemble") or {})
            },
        ),
        paper_selection="user_decides",
        model_calls_during_trading=False,
        zero_qualifiers_acceptable=True,
    )