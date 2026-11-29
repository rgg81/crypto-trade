"""Explicit V14 design. A valid draft cannot authorize research or certify a release.

Calendar intervals are UTC midnight [start,end), chronological training/development/holdout/
catchup with a declared maturity gap. Training-only folds name fit_start/fit_end and start/end.
Execution names a retained engine ABI, full EngineConfig, refit period and cost multipliers.
Evaluation names inference parameters, thresholds and every fixed stress before feedback.
Nothing derives dates, statistical hurdles, exposures or economic effect sizes from V13.
"""

from __future__ import annotations

import copy
import dataclasses
import math
import re

import pandas as pd

from crypto_trade.tournament.v9.artifacts import digest
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.policy import BookLimits, StrategyRuntime, UniverseRule

from .contracts import MAXIMUM_COMPONENT_TESTS

SCHEMA = "top40-v36-design-v1"
STRESS_FAMILIES = (
    "directional_gap",
    "trend_reversal_whipsaw",
    "correlation_concentration",
    "adverse_funding",
    "execution_liquidity",
    "lifecycle_universe_exit",
    "missing_stale_information",
    "joint_shock_restart",
)
THRESHOLDS = (
    "minimum_mean_lower_bound",
    "minimum_sharpe_lower_bound",
    "maximum_drawdown",
    "maximum_worst_day_loss",
    "minimum_active_hour_fraction",
    "minimum_positive_fold_fraction",
    "maximum_annual_turnover",
    "maximum_annual_fill_cost_fraction",
    "maximum_symbol_gross_share",
    "maximum_invalid_decision_share",
    "maximum_underwater_hours",
    # V15 generalisation gates. The V14 holdout showed that breadth and net exposure decided
    # survival (-0.58 correlation between development Sharpe and holdout return), so both are now
    # gated rather than merely measured.
    "minimum_effective_breadth",
    "maximum_absolute_net_exposure",
    "maximum_market_beta",
)


def draft_design():
    """User-chosen V13 resource quantities, with fresh V14 identities and unset evidence choices."""
    return dict(
        schema=SCHEMA,
        edition="top40-v36",
        state="draft",
        objective="falsifiable_economics_generalization_resilience_reliable_net_sharpe",
        roster=dict(
            mode="sequential",
            fresh_conversations=True,
            field_denominator=12,
            assignments=[
                dict(
                    team=f"team-{i:02d}",
                    provider="nvidia",
                    model="nemotron-3-ultra-550b-a55b",
                    reasoning_effort="max",
                    transport="codex",
                )
                for i in range(1, 13)
            ],
        ),
        research_budget=dict(
            rounds=3,
            active_seconds_per_team=16200,
            active_seconds_per_round=5400,
            evaluation_tickets_per_team=36,
            mandatory_diagnostic_tickets=None,
            request_input_token_bound=None,
            request_output_token_bound=None,
            aggregate_token_ceiling=None,
            dollar_cap=None,
        ),
        runtime=dict(python="3.13", cpu_ids=[18], numerical_threads=1),
        calendar=None,
        data=None,
        execution=None,
        evaluation=None,
        evidence_policy=None,
        calibration=None,
        regimes=None,
        generalization=dict(
            schema="top40-v36-generalization-v1",
            decay_weight=0.5,
            signal_test=dict(groups=4, alpha=0.05, min_annual_excess=0.02),
            overfit_budget=dict(max_tunable_params=8, min_ablation_effect_fraction=0.5),
            clock_split=dict(develop_max_fraction=0.40, robustness_min_fraction=0.40, replay_max_fraction=0.20),
            families=["carry", "mean_reversion", "trend", "vol_premium", "neutral_relative_value"],
            frozen_at=None,
            frozen_by=None,
        ),
    )


def utc(value):
    if not isinstance(value, str):
        raise ValueError("an explicit UTC timestamp string is required")
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None or stamp.utcoffset().total_seconds() != 0:
        raise ValueError("timestamps must explicitly use UTC")
    return stamp.tz_convert("UTC")


def interval(value):
    _keys(value, {"start", "end"}, "interval")
    start, end = utc(value["start"]), utc(value["end"])
    if start != start.normalize() or end != end.normalize() or start >= end:
        raise ValueError("intervals need UTC midnight boundaries and a later exclusive end")
    return start, end


def _keys(value, expected, name):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ValueError(f"{name} requires exactly {sorted(expected)}")


def _integer(value, name, minimum=1):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")


def _number(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{name} must be finite")


def _sha(value, name):
    if not isinstance(value, str) or re.fullmatch("[0-9a-f]{64}", value) is None:
        raise ValueError(f"{name} requires a SHA-256 identity")


def _validate_regimes(value, *, frozen):
    """The frozen regime split + risk budget (V36 all-weather evaluation)."""

    if value is None:
        if frozen:
            raise ValueError("freeze the regime split and risk budget before feedback or qualification")
        return
    _keys(
        value,
        {"schema", "evaluation_scope", "classification", "risk_budget", "frozen_at", "frozen_by", "calibration"},
        "regimes",
    )
    if value["schema"] != "top40-v36-regimes-v1":
        raise ValueError("regimes requires the V36 regime schema")
    scope = value["evaluation_scope"]
    if not isinstance(scope, list) or not scope or not set(scope) <= {"training", "development", "holdout", "catchup"}:
        raise ValueError("regime evaluation_scope must be nonempty calendar phases")
    classification = value["classification"]
    _keys(classification, {"block_weeks", "crash_drawdown", "rally_gain"}, "regime classification")
    _integer(classification["block_weeks"], "regime block_weeks")
    for name in ("crash_drawdown", "rally_gain"):
        _number(classification[name], name)
        if not 0 < classification[name] < 1:
            raise ValueError(f"regime {name} must be a fraction in (0,1)")
    budget = value["risk_budget"]
    _keys(
        budget,
        {"beta_ceiling", "net_ceiling", "rally_capture_fraction", "crash_max_drawdown",
         "crash_worst_day", "crash_basket_margin", "chop_min_carry"},
        "regime risk_budget",
    )
    for name in budget:
        _number(budget[name], name)
    for name in ("beta_ceiling", "net_ceiling", "rally_capture_fraction", "crash_max_drawdown", "crash_worst_day"):
        if budget[name] <= 0:
            raise ValueError(f"regime risk_budget {name} must be positive")
    for name in ("frozen_at", "frozen_by", "calibration"):
        if not isinstance(value[name], str) or not value[name]:
            raise ValueError(f"regimes {name} must be a nonempty string")


def _validate_generalization(value, *, frozen):
    _keys(
        value,
        {"schema", "decay_weight", "signal_test", "overfit_budget", "clock_split", "families", "frozen_at", "frozen_by"},
        "generalization",
    )
    if value["schema"] != "top40-v36-generalization-v1":
        raise ValueError("generalization schema must be top40-v36-generalization-v1")
    _number(value["decay_weight"], "decay_weight")
    if not 0.0 <= value["decay_weight"] <= 2.0:
        raise ValueError("decay_weight must be within [0, 2]")
    _keys(value["signal_test"], {"groups", "alpha", "min_annual_excess"}, "signal_test")
    _integer(value["signal_test"]["groups"], "signal_test groups", minimum=2)
    _number(value["signal_test"]["alpha"], "signal_test alpha")
    _number(value["signal_test"]["min_annual_excess"], "min_annual_excess")
    if value["signal_test"]["min_annual_excess"] < 0:
        raise ValueError("min_annual_excess must be non-negative")
    _keys(value["overfit_budget"], {"max_tunable_params", "min_ablation_effect_fraction"}, "overfit_budget")
    _integer(value["overfit_budget"]["max_tunable_params"], "max_tunable_params")
    _number(value["overfit_budget"]["min_ablation_effect_fraction"], "min_ablation_effect_fraction")
    _keys(
        value["clock_split"],
        {"develop_max_fraction", "robustness_min_fraction", "replay_max_fraction"},
        "clock_split",
    )
    cs = value["clock_split"]
    for name in cs:
        _number(cs[name], name)
        if not 0.0 <= cs[name] <= 1.0:
            raise ValueError("clock split fractions must be within [0, 1]")
    if cs["develop_max_fraction"] + cs["replay_max_fraction"] > 1.0:
        raise ValueError("develop + replay caps cannot exceed the whole clock")
    if cs["robustness_min_fraction"] > 1.0 - cs["replay_max_fraction"]:
        raise ValueError("robustness minimum must fit alongside the replay cap")
    if not isinstance(value["families"], list) or len(value["families"]) < 2:
        raise ValueError("at least two economically distinct strategy families are required")
    if len(value["families"]) != len(set(value["families"])):
        raise ValueError("strategy families must be distinct")
    if frozen and (value["frozen_at"] is None or value["frozen_by"] is None):
        raise ValueError("freeze the generalization criteria with provenance before feedback")


def validate_design(value, *, require_frozen=False):
    value = copy.deepcopy(value)
    _keys(value, draft_design(), "V14 design")
    if value["schema"] != SCHEMA or value["edition"] != "top40-v36":
        raise ValueError("a V14-native design is required")
    if value["state"] not in ("draft", "frozen"):
        raise ValueError("design state must be draft or frozen")
    if value["objective"] != draft_design()["objective"]:
        raise ValueError(
            "V14 objective must retain economic/generalization/resilience/Sharpe gates"
        )
    frozen = require_frozen or value["state"] == "frozen"
    if require_frozen and value["state"] != "frozen":
        raise ValueError("freeze the complete design before feedback or qualification")
    _keys(value["runtime"], {"python", "cpu_ids", "numerical_threads"}, "runtime")
    if value["runtime"] != draft_design()["runtime"]:
        raise ValueError("V14 requires its own Python 3.13, CPU18 and one numerical thread")
    roster = value["roster"]
    _keys(roster, {"mode", "fresh_conversations", "field_denominator", "assignments"}, "roster")
    if roster["mode"] != "sequential" or roster["fresh_conversations"] is not True:
        raise ValueError("V14 teams require sequential fresh conversations")
    _integer(roster["field_denominator"], "original field denominator")
    if not isinstance(roster["assignments"], list):
        raise ValueError("explicit team assignments are required")
    names = []
    for assignment in roster["assignments"]:
        _keys(
            assignment, {"team", "provider", "model", "reasoning_effort", "transport"}, "assignment"
        )
        if any(not isinstance(item, str) or not item.strip() for item in assignment.values()):
            raise ValueError(
                "team, provider, model, reasoning effort and transport must be explicit"
            )
        if re.fullmatch("team-[0-9]{2}", assignment["team"]) is None:
            raise ValueError("team names require team-NN identities")
        names.append(assignment["team"])
    if len(names) != len(set(names)) or len(names) > roster["field_denominator"]:
        raise ValueError("duplicate teams or assignments exceeding the original field")
    if frozen and len(names) != roster["field_denominator"]:
        raise ValueError("freeze the full original field, retaining absent/failed team slots")
    budget = value["research_budget"]
    _keys(budget, draft_design()["research_budget"], "research budget")
    for name in (
        "rounds",
        "active_seconds_per_team",
        "active_seconds_per_round",
        "evaluation_tickets_per_team",
    ):
        _integer(budget[name], name)
    if budget["active_seconds_per_round"] * budget["rounds"] < budget["active_seconds_per_team"]:
        raise ValueError("round clocks cannot supply the declared team active-time allocation")
    for name in (
        "mandatory_diagnostic_tickets",
        "request_input_token_bound",
        "request_output_token_bound",
    ):
        if budget[name] is not None:
            _integer(budget[name], name)
        elif frozen:
            raise ValueError(f"freeze {name} before research")
    reserve = budget["mandatory_diagnostic_tickets"]
    if reserve is not None and reserve >= budget["evaluation_tickets_per_team"]:
        raise ValueError("reserve mandatory diagnostics while retaining an exploration ticket")
    if budget["aggregate_token_ceiling"] is not None:
        raise ValueError("V14 meters usage without an aggregate token admission ceiling")
    if budget["dollar_cap"] is not None:
        _number(budget["dollar_cap"], "dollar cap")
        if budget["dollar_cap"] <= 0:
            raise ValueError("a declared dollar cap must be positive")
    for name in ("calendar", "data", "execution", "evaluation", "evidence_policy", "calibration"):
        if value[name] is None and frozen:
            raise ValueError(f"freeze explicit V14 {name} before feedback")
    if value["calibration"] is not None:
        _sha(value["calibration"], "organizer calibration receipt")
    if value["evidence_policy"] is not None:
        from .evidence import validate_policy

        value["evidence_policy"] = validate_policy(
            value["evidence_policy"], require_calibration=frozen or value["calibration"] is not None
        )
        if value["calibration"] != value["evidence_policy"]["calibration"]:
            raise ValueError("economic and numerical rules must bind the same calibration")
    _validate_regimes(value["regimes"], frozen=frozen)
    _validate_generalization(value["generalization"], frozen=frozen)
    calendar = value["calendar"]
    if calendar is not None:
        _keys(
            calendar,
            {
                "training",
                "development",
                "holdout",
                "catchup",
                "label_horizon_days",
                "maturity_gap_days",
            },
            "calendar",
        )
        _integer(calendar["label_horizon_days"], "label horizon")
        _integer(calendar["maturity_gap_days"], "maturity gap", minimum=0)
        if calendar["maturity_gap_days"] < calendar["label_horizon_days"]:
            raise ValueError("maturity gaps must cover the maximum label horizon")
        previous = None
        for name in ("training", "development", "holdout", "catchup"):
            start, end = interval(calendar[name])
            if previous is not None and start < previous + pd.Timedelta(
                days=calendar["maturity_gap_days"]
            ):
                raise ValueError("chronological periods must retain their maturity gaps")
            previous = end
    data = value["data"]
    if data is not None:
        _keys(data, {"identity", "market", "coverage", "evidence_class", "prior_exposure"}, "data")
        if data["identity"] is not None or frozen:
            _sha(data["identity"], "V14 data")
        if not isinstance(data["market"], str) or not data["market"]:
            raise ValueError("declare the actual market")
        lo, hi = interval(data["coverage"])
        if data["evidence_class"] not in (
            "retrospective_screening",
            "unseen_confirmation",
            "synthetic",
        ):
            raise ValueError(
                "declare retrospective screening, unseen confirmation or synthetic evidence"
            )
        if not isinstance(data["prior_exposure"], list):
            raise ValueError("prior exposure must remain an explicit evidence list")
        for exposure in data["prior_exposure"]:
            _keys(exposure, {"period", "evidence", "description"}, "prior exposure")
            interval(exposure["period"])
            _sha(exposure["evidence"], "prior exposure evidence")
            if not isinstance(exposure["description"], str) or not exposure["description"]:
                raise ValueError("describe consumed prior exposure")
        if data["evidence_class"] == "unseen_confirmation" and data["prior_exposure"]:
            raise ValueError("consumed historical evidence cannot be labelled unseen")
        if calendar is not None and (
            lo > interval(calendar["training"])[0] or hi < interval(calendar["catchup"])[1]
        ):
            raise ValueError("data coverage must cover every declared phase")
    execution = value["execution"]
    if execution is not None:
        _keys(
            execution,
            {
                "engine_abi",
                "engine_config",
                "governor_drawdown",
                "book_limits",
                "strategy_runtime",
                "universe_rule",
                "native_cli_version",
                "cost_multipliers",
                "refit_weeks",
            },
            "execution",
        )
        if execution["engine_abi"] != "retained-top40-v9-coupled-v1":
            raise ValueError("pin the actual retained coupled engine ABI")
        if execution["cost_multipliers"] != [1.0, 2.0]:
            raise ValueError(
                "the retained coupled route supports explicit normal and doubled costs"
            )
        _keys(
            execution["engine_config"],
            {field.name for field in dataclasses.fields(EngineConfig)},
            "complete EngineConfig",
        )
        EngineConfig(**execution["engine_config"])
        _keys(
            execution["book_limits"],
            {field.name for field in dataclasses.fields(BookLimits)},
            "complete book limits",
        )
        _keys(
            execution["strategy_runtime"],
            {field.name for field in dataclasses.fields(StrategyRuntime)},
            "complete strategy runtime",
        )
        BookLimits(**execution["book_limits"])
        StrategyRuntime(**execution["strategy_runtime"])
        limits = execution["book_limits"]
        for name, item in limits.items():
            _number(item, "book limit " + name)
        for name in ("min_positions", "max_positions"):
            _integer(limits[name], name, minimum=0 if name == "min_positions" else 1)
        if (
            limits["min_positions"] > limits["max_positions"]
            or not 0 <= limits["min_abs_weight"] <= limits["max_abs_weight"] <= 1
            or not 0 < limits["gross"] <= 1
            or limits["gross_tolerance"] < 0
            or not 0 < limits["min_stop"] <= limits["max_stop"] < 1
        ):
            raise ValueError(
                "book limits must retain bounded weights, gross exposure and stop distances"
            )
        runtime = execution["strategy_runtime"]
        for name, item in runtime.items():
            _number(item, "strategy runtime " + name)
            if item < 0:
                raise ValueError("strategy runtime bounds cannot be negative")
        if (
            runtime["cpu_seconds_per_decision"] <= 0
            or runtime["wall_seconds_per_decision"] < runtime["cpu_seconds_per_decision"]
        ):
            raise ValueError("positive CPU and adequate wall decision bounds are required")
        if not 0 <= runtime["max_invalid_week_fraction"] <= 1:
            raise ValueError("invalid-week allowance must be a fraction")
        _integer(runtime["run_seed"], "strategy run seed", minimum=0)
        if (
            not math.isfinite(execution["engine_config"]["participation"])
            or not 0 < execution["engine_config"]["participation"] <= 1
        ):
            raise ValueError("V14 requires an explicit finite participation fraction")
        _keys(
            execution["universe_rule"],
            {field.name for field in dataclasses.fields(UniverseRule)},
            "complete universe rule",
        )
        from crypto_trade.tournament.v9.universe import check_rule

        check_rule(UniverseRule(**execution["universe_rule"]))
        if (
            not isinstance(execution["native_cli_version"], str)
            or re.fullmatch(
                r"[0-9]+\.[0-9]+\.[0-9]+(?:-synthetic)?", execution["native_cli_version"]
            )
            is None
        ):
            raise ValueError("freeze an explicit freshly qualified native CLI version")
        if (
            data is not None
            and data["evidence_class"] != "synthetic"
            and execution["native_cli_version"].endswith("-synthetic")
        ):
            raise ValueError("a synthetic CLI identity cannot authorize actual native research")
        if execution["governor_drawdown"] != 0.15:
            raise ValueError("the retained account-state ABI pins its governor to 0.15")
        _integer(execution["refit_weeks"], "refit period")
    evaluation = value["evaluation"]
    if evaluation is not None:
        _keys(
            evaluation,
            {
                "inference",
                "thresholds",
                "phase_gates",
                "holdout_consistency",
                "grouped_mean_inference",
                "folds",
                "stresses",
            },
            "evaluation",
        )
        _keys(
            evaluation["phase_gates"],
            {"development", "holdout", "catchup"},
            "phase-specific numerical gates",
        )
        for name, gate in evaluation["phase_gates"].items():
            _keys(gate, {"minimum_net_sharpe", "require_inference"}, "phase gate")
            if gate["require_inference"] is not (name == "holdout"):
                raise ValueError(
                    "only the primary holdout requires independent numerical inference"
                )
            if name == "catchup":
                if gate["minimum_net_sharpe"] is not None:
                    raise ValueError("catch-up retains safety gates and descriptive economics")
            else:
                _number(gate["minimum_net_sharpe"], name + " point Sharpe")
                if gate["minimum_net_sharpe"] < 0:
                    raise ValueError("point economics must retain a nonnegative Sharpe hurdle")
        consistency = evaluation["holdout_consistency"]
        _keys(
            consistency,
            {"block_weeks", "blocks", "minimum_block_net_return", "minimum_remainder_net_return"},
            "holdout concentration gates",
        )
        _integer(consistency["block_weeks"], "fixed holdout block weeks")
        _integer(consistency["blocks"], "fixed holdout block count", minimum=2)
        for name in ("minimum_block_net_return", "minimum_remainder_net_return"):
            _number(consistency[name], name)
        if not -1 < consistency["minimum_block_net_return"] < 0:
            raise ValueError("the fixed-block loss bound must be between complete loss and zero")
        if consistency["minimum_remainder_net_return"] < 0:
            raise ValueError("the holdout remainder must retain nonnegative net economics")
        if calendar is not None:
            holdout_start, holdout_end = interval(calendar["holdout"])
            if holdout_end - holdout_start != pd.Timedelta(
                weeks=consistency["block_weeks"] * consistency["blocks"]
            ):
                raise ValueError("fixed holdout blocks must cover the complete declared holdout")
        inference = evaluation["inference"]
        _keys(inference, {"alpha", "bootstrap_samples", "block_days", "seed"}, "inference")
        _number(inference["alpha"], "field error probability")
        if not 0 < inference["alpha"] < 0.5:
            raise ValueError("field error probability must be between zero and one half")
        for name in ("bootstrap_samples", "block_days"):
            _integer(inference[name], name)
        _integer(inference["seed"], "bootstrap seed", minimum=0)
        if not 100 <= inference["bootstrap_samples"] <= 100_000:
            raise ValueError("bootstrap samples must be bounded from 100 to 100000")
        if inference["bootstrap_samples"] * inference["alpha"] / roster["field_denominator"] < 1:
            raise ValueError("bootstrap grid cannot resolve the field-adjusted tail")
        thresholds = evaluation["thresholds"]
        _keys(thresholds, THRESHOLDS, "predeclared numerical thresholds")
        for name in THRESHOLDS:
            _number(thresholds[name], name)
        grouped = evaluation["grouped_mean_inference"]
        _keys(grouped, {"method", "alpha", "minimum_mean_lower_bound"}, "grouped mean inference")
        _number(grouped["alpha"], "grouped field alpha")
        _number(grouped["minimum_mean_lower_bound"], "grouped mean hurdle")
        if (
            grouped["method"] != "fixed_chronological_group_mean_t_v1"
            or grouped["alpha"] != inference["alpha"]
            or grouped["minimum_mean_lower_bound"] != thresholds["minimum_mean_lower_bound"]
        ):
            raise ValueError("grouped inference must retain the global field alpha and mean hurdle")
        if consistency["blocks"] > 14 or inference["alpha"] / roster["field_denominator"] > 0.05:
            raise ValueError(
                "grouped t inference requires at most 14 groups and a one-sided tail <=.05"
            )
        if (
            data is not None
            and data["evidence_class"] != "synthetic"
            and (consistency["block_weeks"] != 13 or consistency["blocks"] < 4)
        ):
            raise ValueError(
                "actual V14 grouped inference retains fixed 13-week holdout blocks and at "
                "least four of them; the count is the holdout length divided by 13 weeks, "
                "not a frozen number"
            )
        for name in (
            "maximum_drawdown",
            "maximum_worst_day_loss",
            "minimum_active_hour_fraction",
            "minimum_positive_fold_fraction",
        ):
            if not 0 < thresholds[name] <= 1:
                raise ValueError(f"{name} must be a fraction in (0,1]")
        if (
            thresholds["minimum_mean_lower_bound"] < 0
            or thresholds["minimum_sharpe_lower_bound"] < 0
        ):
            raise ValueError("reliability gates must retain nonnegative net-economic lower bounds")
        if thresholds["maximum_drawdown"] > 0.15:
            raise ValueError("V14 evaluation cannot relax the retained account governor")
        for name in (
            "maximum_annual_turnover",
            "maximum_annual_fill_cost_fraction",
            "maximum_underwater_hours",
        ):
            if thresholds[name] <= 0:
                raise ValueError(f"{name} must be positive")
        for name in ("maximum_symbol_gross_share",):
            if not 0 < thresholds[name] <= 1:
                raise ValueError(f"{name} must be a fraction in (0,1]")
        if not 0 <= thresholds["maximum_invalid_decision_share"] <= 0.05:
            raise ValueError("invalid-decision tolerance must stay within 0..5% of decisions")
        folds = evaluation["folds"]
        if not isinstance(folds, list) or len(folds) < 2:
            raise ValueError("at least two predeclared chronological training folds are required")
        previous, names = None, set()
        for fold in folds:
            _keys(fold, {"id", "fit_start", "fit_end", "start", "end"}, "fold")
            if not isinstance(fold["id"], str) or not fold["id"] or fold["id"] in names:
                raise ValueError("fold identities must be nonempty and unique")
            names.add(fold["id"])
            start, end = interval({key: fold[key] for key in ("start", "end")})
            fit_start, fit_end = interval(dict(start=fold["fit_start"], end=fold["fit_end"]))
            if fit_end > start or (previous is not None and start < previous):
                raise ValueError("folds require chronological disjoint outcomes after fit end")
            if (end - start).days < max(2, inference["block_days"]):
                raise ValueError("each fold must support the declared dependence block")
            if calendar is not None:
                train_lo, train_hi = interval(calendar["training"])
                if (
                    fit_start < train_lo
                    or end > train_hi
                    or fit_end + pd.Timedelta(days=calendar["maturity_gap_days"]) > start
                ):
                    raise ValueError("training folds require authorized data and mature labels")
            previous = end
        stresses = evaluation["stresses"]
        if not isinstance(stresses, list) or not stresses:
            raise ValueError("predeclare coherent stress scenarios")
        names, families = set(), set()
        for stress in stresses:
            _keys(
                stress, {"id", "family", "parameters", "maximum_drawdown", "maximum_loss"}, "stress"
            )
            if not isinstance(stress["id"], str) or not stress["id"] or stress["id"] in names:
                raise ValueError("stress identities must be nonempty and unique")
            names.add(stress["id"])
            if stress["family"] not in STRESS_FAMILIES:
                raise ValueError("stress family is outside the V14 resilience contract")
            families.add(stress["family"])
            if not isinstance(stress["parameters"], dict) or not stress["parameters"]:
                raise ValueError("declare coherent stress severity and behavior parameters")
            for name in ("maximum_drawdown", "maximum_loss"):
                _number(stress[name], name)
                if not 0 < stress[name] <= 1:
                    raise ValueError("stress limits must be loss fractions in (0,1]")
            from .stress import validate_stress_spec

            validate_stress_spec(stress)
        if frozen and families != set(STRESS_FAMILIES):
            raise ValueError("all V14 stress families are mandatory before outer admission")
        if (
            value["evidence_policy"] is not None
            and data is not None
            and data["evidence_class"] != "synthetic"
        ):
            policy = value["evidence_policy"]
            expected = {
                digest(dict(stage="training", period={key: fold[key] for key in ("start", "end")}))
                for fold in folds
            }
            actual = {digest(item) for item in policy["authorized_periods"]}
            if actual != expected or set(policy["cost_multipliers"]) != {1.0, 2.0}:
                raise ValueError(
                    "economic evidence must cover every chronological OOF fold at both costs"
                )
            # A component must cover every period x kind x cost. If the calendar can demand more
            # tests than a registration may declare, nobody can submit and the edition is dead on
            # arrival. Check it at freeze time, not in the participant's last minutes.
            required = (
                len(policy["authorized_periods"])
                * len(policy["required_comparisons"])
                * len(policy["cost_multipliers"])
            )
            if required > MAXIMUM_COMPONENT_TESTS:
                raise ValueError(
                    f"the frozen calendar requires {required} comparison tests per component "
                    f"({len(policy['authorized_periods'])} periods x "
                    f"{len(policy['required_comparisons'])} kinds x "
                    f"{len(policy['cost_multipliers'])} costs) but a registration may declare at "
                    f"most {MAXIMUM_COMPONENT_TESTS}: the edition would be unsatisfiable"
                )
    return value


def design_status(value):
    value = validate_design(value)
    missing = [
        name
        for name in (
            "calendar",
            "data",
            "execution",
            "evaluation",
            "evidence_policy",
            "calibration",
        )
        if value[name] is None
    ]
    missing.extend(
        "research_budget." + key
        for key, item in value["research_budget"].items()
        if item is None and key not in ("dollar_cap", "aggregate_token_ceiling")
    )
    if value["data"] is not None and value["data"]["identity"] is None:
        missing.append("data.identity")
    return dict(
        schema=SCHEMA,
        identity=digest(value),
        state=value["state"],
        complete=not missing,
        remaining_design_fields=missing,
        research_authorized=False,
        launch_authority=False,
        participant_runtime_qualified=False,
        statistical_eligibility=None,
    )