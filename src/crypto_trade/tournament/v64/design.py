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

SCHEMA = "top40-v64-design-v1"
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
    "minimum_positive_fold_fraction_stress",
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


OPTIONAL_THRESHOLDS = (
    "maximum_net_to_gross_ratio",
    "maximum_bear_fold_drawdown",
    "minimum_bear_fold_mean_sharpe",
    "bear_fold_ids",
    "crisis_fold_ids",
    "crisis_fold_maximum_drawdown",
    "crisis_fold_maximum_loss",
    "crisis_set_maximum_loss",
    "sealed_fold_ids",
    "research_fold_ids",
    # R5-B (organizer ruling 2026-12-26, option B): verdict reference selectors. "sleeve" judges
    # fold wins and the underwater clause against the book's own market exposure (see
    # generalization.fold_gates / _underwater_check); "absolute" preserves the legacy reading.
    "fold_reference",
    "underwater_reference",
)


DRAFT_MODEL_FAMILIES = {
    # Model attributability was sacrificed for token economy in V54 and stays sacrificed here:
    # All-twelve `auto`: the organizer optimizes token-plan spend; model attributability is
    # deliberately traded away (V53 lesson recorded in private receipts).
    **{f"team-{i:02d}": "auto" for i in range(1, 13)},
    "team-11": "auto", "team-12": "auto",
}


def draft_design():
    """Fresh V64 design defaults: 12 teams (all Alibaba token-plan `auto`, per organizer
    token-economy directive) on the Hermes harness, regime-scorecard gates, severity-ladder stress
    lab, fixed regimes, two-layer risk, Stage-2 ensemble."""
    return dict(
        schema=SCHEMA,
        edition="top40-v64",
        state="draft",
        objective="falsifiable_economics_generalization_resilience_reliable_net_sharpe",
        roster=dict(
            mode="sequential",
            fresh_conversations=True,
            field_denominator=12,
            assignments=[
                dict(
                    team=f"team-{i:02d}",
                    provider="alibaba",
                    model=DRAFT_MODEL_FAMILIES[f"team-{i:02d}"],
                    reasoning_effort="max",
                    transport="hermes",
                )
                for i in range(1, 13)
            ],
        ),
        research_budget=dict(
            rounds=5,
            active_seconds_per_team=27000,
            active_seconds_per_round=5400,
            evaluation_tickets_per_team=12,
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
            schema="top40-v64-generalization-v1",
            decay_weight=0.5,
            signal_test=dict(
                groups=24,
                alpha=0.05,
                min_annual_excess=0.02,
                vol_matched=True,
                require_down_regime_nonnegative=True,
            ),
            overfit_budget=dict(max_tunable_params=5, min_ablation_effect_fraction=0.5),
            clock_split=dict(develop_max_fraction=0.40, robustness_min_fraction=0.40, replay_max_fraction=0.20),
            families=[
                "trend",
                "neutral_relative_value",
                "carry",
                "regime_gated_mean_reversion",
                "convex_vol_breakout",
            ],
            stage2_ensemble=dict(
                require_is_passed=True,
                require_ablation_certified=False,
                require_signal_certified=True,
                require_stresses_passed=True,
                one_per_family=True,
                max_pairwise_is_corr=0.55,
                min_families=3,
                cross_model_bonus=0.0,
                weighting="equal",
                max_abs_net=0.45,
                max_net_ratio=0.45,
                portfolio_dd_throttle=dict(soft_dd=0.04, hard_dd=0.08, min_scale=0.25),
            ),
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
    """The frozen regime split + risk budget (V64 all-weather evaluation)."""

    if value is None:
        if frozen:
            raise ValueError("freeze the regime split and risk budget before feedback or qualification")
        return
    expected_regimes = {
        "schema", "evaluation_scope", "classification", "risk_budget", "frozen_at",
        "frozen_by", "calibration",
    }
    _optional_regime_keys = {k for k in ("family_tiers",) if k in value}
    if "feasibility_carry_daily" in value:
        # V64-A1: the toy-path carry subsidy is DELETED law. A risk-free daily credit must never
        # stand in for a legal witness passing the engine (V61 addendum F1).
        raise ValueError(
            "feasibility_carry_daily is removed: V64 feasibility is certified by engine replay "
            "of kit-legal witnesses under real costs and funding"
        )
    if not isinstance(value, dict) or set(value) - _optional_regime_keys != expected_regimes:
        raise ValueError(f"regimes requires exactly {sorted(expected_regimes)} (+optional family_tiers)")
    # V64-A2: two-tier sleeve mandates — every frozen family must be tiered explicitly.
    if "family_tiers" in value:
        from .templates import FAMILY_NAMES
        tiers = value["family_tiers"]
        if not isinstance(tiers, dict) or set(tiers) != set(FAMILY_NAMES):
            raise ValueError("regimes.family_tiers must name every frozen strategy family exactly once")
        if any(tier not in ("market_neutral", "directional") for tier in tiers.values()):
            raise ValueError("regimes.family_tiers values must be market_neutral or directional")
    if value["schema"] != "top40-v64-regimes-v3":
        raise ValueError("regimes requires the V64 regime schema")
    scope = value["evaluation_scope"]
    if not isinstance(scope, list) or not scope or not set(scope) <= {"training", "development", "holdout", "catchup"}:
        raise ValueError("regime evaluation_scope must be nonempty calendar phases")
    classification = value["classification"]
    allowed_cls = {"block_weeks", "crash_drawdown", "rally_gain", "crash_return"}
    required_cls = {"block_weeks", "crash_drawdown", "rally_gain"}
    if not isinstance(classification, dict) or not (required_cls <= set(classification) <= allowed_cls):
        raise ValueError(f"regime classification requires {sorted(required_cls)} (optional: crash_return)")
    _integer(classification["block_weeks"], "regime block_weeks")
    for name in ("crash_drawdown", "rally_gain"):
        _number(classification[name], name)
        if not 0 < classification[name] < 1:
            raise ValueError(f"regime {name} must be a fraction in (0,1)")
    if "crash_return" in classification:
        _number(classification["crash_return"], "crash_return")
        if not -1 < classification["crash_return"] < 0:
            raise ValueError("regime crash_return must be in (-1, 0)")
    budget = value["risk_budget"]
    allowed_rb = {
        "beta_ceiling",
        "net_ceiling",
        "net_ratio_ceiling",
        "rally_capture_fraction",
        "rally_vol_capture_fraction",
        "rally_min_raw_capture",
        "rally_min_window_fraction",
        "rally_max_loss",
        "min_vol_footprint",
        "minimum_regime_windows",
        "crash_max_drawdown",
        "crash_worst_day",
        "crash_basket_margin",
        "chop_alpha_tolerance",
        "chop_max_loss",
        "chop_crash_like_drawdown",
    }
    required_rb = {
        "beta_ceiling",
        "net_ceiling",
        "crash_max_drawdown",
        "crash_worst_day",
        "crash_basket_margin",
        "chop_alpha_tolerance",
        "chop_max_loss",
        "rally_min_window_fraction",
        "rally_max_loss",
    }
    if not isinstance(budget, dict) or not (required_rb <= set(budget) <= allowed_rb):
        raise ValueError(f"regime risk_budget keys outside {sorted(allowed_rb)}")
    if "rally_vol_capture_fraction" not in budget and "rally_capture_fraction" not in budget:
        raise ValueError("regime risk_budget requires rally_vol_capture_fraction (or rally_capture_fraction)")
    for name in budget:
        if budget[name] is not None:
            _number(budget[name], name)
    for name in ("beta_ceiling", "net_ceiling", "crash_max_drawdown", "crash_worst_day"):
        if budget[name] <= 0:
            raise ValueError(f"regime risk_budget {name} must be positive")
    if budget.get("rally_vol_capture_fraction") is not None and budget["rally_vol_capture_fraction"] <= 0:
        raise ValueError("regime risk_budget rally_vol_capture_fraction must be positive")
    if budget.get("rally_capture_fraction") is not None and budget["rally_capture_fraction"] <= 0:
        raise ValueError("regime risk_budget rally_capture_fraction must be positive")
    if not 0 < budget.get("rally_min_window_fraction", 1) <= 1:
        raise ValueError("regime risk_budget rally_min_window_fraction must be in (0, 1]")
    if budget.get("rally_max_loss", 0) <= 0:
        raise ValueError("regime risk_budget rally_max_loss must be positive")
    if budget.get("chop_alpha_tolerance", 0) < 0:
        raise ValueError("regime risk_budget chop_alpha_tolerance must be non-negative")
    if budget.get("chop_max_loss", 0) <= 0:
        raise ValueError("regime risk_budget chop_max_loss must be positive")
    if budget.get("net_ratio_ceiling") is not None and not 0 < budget["net_ratio_ceiling"] <= 1:
        raise ValueError("regime risk_budget net_ratio_ceiling must be in (0, 1]")
    if budget.get("rally_min_raw_capture") is not None and budget["rally_min_raw_capture"] <= 0:
        raise ValueError("regime risk_budget rally_min_raw_capture must be positive")
    if budget.get("minimum_regime_windows") is not None:
        if not isinstance(budget["minimum_regime_windows"], int) or budget["minimum_regime_windows"] < 1:
            raise ValueError("regime risk_budget minimum_regime_windows must be a positive int")
    if budget.get("min_vol_footprint") is not None and budget["min_vol_footprint"] <= 0:
        raise ValueError("regime risk_budget min_vol_footprint must be positive")
    if budget.get("chop_crash_like_drawdown") is not None and not 0 < budget["chop_crash_like_drawdown"] < 1:
        raise ValueError("regime risk_budget chop_crash_like_drawdown must be in (0, 1)")
    for name in ("frozen_at", "frozen_by", "calibration"):
        if not isinstance(value[name], str) or not value[name]:
            raise ValueError(f"regimes {name} must be a nonempty string")


def _validate_generalization(value, *, frozen):
    allowed_gen = {
        "schema",
        "decay_weight",
        "signal_test",
        "overfit_budget",
        "clock_split",
        "families",
        "stage2_ensemble",
        "frozen_at",
        "frozen_by",
        # V64 pre-registered additions (V54 brief P1-P6); optional so drafts stay valid,
        # but a frozen design that carries them must satisfy their own sub-schemas.
        "fold_layers",
        "materiality",
        "rally_participation",
        "capacity",
        "mechanism_registry",
        "stress_certification",
    }
    optional_gen = {
        "stage2_ensemble",
        "fold_layers",
        "materiality",
        "rally_participation",
        "capacity",
        "mechanism_registry",
        "stress_certification",
    }
    required_gen = allowed_gen - optional_gen
    if not isinstance(value, dict) or not (required_gen <= set(value) <= allowed_gen):
        raise ValueError(f"generalization requires {sorted(required_gen)} (optional: {sorted(optional_gen)})")
    if value["schema"] != "top40-v64-generalization-v1":
        raise ValueError("generalization schema must be top40-v64-generalization-v1")
    gl = value.get("fold_layers")
    if gl is not None:
        # V64-A6: the hidden sealed/research split is DELETED law (addendum F4.2: the "sealed"
        # folds live inside the mounted tape, so the selection was label-level theatre). The
        # transparent law names every fold and scores the minimax across all of them.
        if gl.get("schema") != "top40-v64-fold-layers-v2" or gl.get("policy") != "transparent_minimax":
            raise ValueError("fold_layers requires schema top40-v64-fold-layers-v2 with "
                             "policy transparent_minimax (V64-A6)")
        if "sealed_fold_ids" in gl or "research_fold_ids" in gl:
            raise ValueError("fold_layers must not name hidden layers (V64-A6)")
        if not isinstance(gl.get("rationale"), str) or not gl["rationale"]:
            raise ValueError("fold_layers.rationale must be a nonempty string")
    mat = value.get("materiality")
    if mat is not None:
        _number(mat["minimum_annual_net_return"], "materiality.minimum_annual_net_return")
        if not 0 < mat["minimum_annual_net_return"] < 1:
            raise ValueError("materiality bar must be a fraction of NAV in (0,1)")
        if mat.get("layer") not in (None, "all"):
            raise ValueError("materiality layer must be the transparent validation layer (all)")
    rp = value.get("rally_participation")
    if rp is not None:
        for key in ("minimum_capture_rate", "minimum_basket_upside"):
            _number(rp[key], f"rally_participation.{key}")
            if not 0 < rp[key] <= 1:
                raise ValueError(f"rally_participation.{key} must be in (0,1]")
        _number(rp.get("cost_multiplier", 2.0), "rally_participation.cost_multiplier")
        if "score_weight" in rp:
            _number(rp["score_weight"], "rally_participation.score_weight")
            if not 0.0 <= rp["score_weight"] <= 2.0:
                raise ValueError("rally_participation.score_weight must be in [0, 2]")
    cap = value.get("capacity")
    if cap is not None:
        if not isinstance(cap.get("halvings"), list) or not cap["halvings"]:
            raise ValueError("capacity requires halvings")
        for h in cap["halvings"]:
            _number(h, "capacity.halvings")
            if not 0 < h <= 1:
                raise ValueError("capacity halvings must be in (0,1]")
        if cap.get("mode") != "rank_only":
            raise ValueError("capacity.mode must be rank_only (P4 is ranking, not a gate)")
    sc = value.get("stress_certification")
    if sc is not None:
        if sc.get("schema") != "top40-v64-stress-certification-v1":
            raise ValueError("stress_certification schema must be top40-v64-stress-certification-v1")
        for key in ("bear_suite", "rally_suite", "bear_ladder", "rally_ladder", "certification_draws"):
            if not isinstance(sc.get(key), list) or not sc[key]:
                raise ValueError(f"stress_certification.{key} must be a non-empty list")
        for key in ("bear_ladder", "rally_ladder"):
            for x in sc[key]:
                _number(x, f"stress_certification.{key}")
                if x <= 0:
                    raise ValueError(f"stress_certification.{key} rungs must be positive")
        bs = sc.get("block_sign") or {}
        _integer(bs.get("block_weeks", 13), "stress_certification.block_sign.block_weeks", minimum=4)
        _number(bs.get("minimum_positive_fraction", 0.5), "stress_certification.block_sign.minimum_positive_fraction")
    mr = value.get("mechanism_registry")
    if mr is not None:
        if mr.get("schema") != "top40-v64-mechanism-registry-v1":
            raise ValueError("mechanism_registry schema must be top40-v64-mechanism-registry-v1")
        if not isinstance(mr.get("families"), dict) or not mr["families"]:
            raise ValueError("mechanism_registry requires families")
        for fam, spec in mr["families"].items():
            if not isinstance(spec, dict) or "mechanism" not in spec or "predictions" not in spec:
                raise ValueError(f"mechanism_registry family {fam} requires mechanism and predictions")
            if spec.get("sleeve") and spec["predictions"]:
                raise ValueError(f"mechanism_registry family {fam}: sleeves declare no pay predictions")
    _number(value["decay_weight"], "decay_weight")
    if not 0.0 <= value["decay_weight"] <= 2.0:
        raise ValueError("decay_weight must be within [0, 2]")
    st = value["signal_test"]
    allowed_st = {"groups", "alpha", "min_annual_excess", "vol_matched", "require_down_regime_nonnegative"}
    required_st = {"groups", "alpha", "min_annual_excess"}
    if not isinstance(st, dict) or not (required_st <= set(st) <= allowed_st):
        raise ValueError(f"signal_test requires {sorted(required_st)}")
    _integer(st["groups"], "signal_test groups", minimum=2)
    _number(st["alpha"], "signal_test alpha")
    _number(st["min_annual_excess"], "min_annual_excess")
    if st["min_annual_excess"] < 0:
        raise ValueError("min_annual_excess must be non-negative")
    if "vol_matched" in st and type(st["vol_matched"]) is not bool:
        raise ValueError("signal_test vol_matched must be boolean")
    if "require_down_regime_nonnegative" in st and type(st["require_down_regime_nonnegative"]) is not bool:
        raise ValueError("signal_test require_down_regime_nonnegative must be boolean")
    if "stage2_ensemble" in value and value["stage2_ensemble"] is not None:
        ens = value["stage2_ensemble"]
        if not isinstance(ens, dict):
            raise ValueError("stage2_ensemble must be a dict")
        _integer(ens["min_families"], "stage2_ensemble min_families", minimum=2)
        _number(ens["max_pairwise_is_corr"], "stage2_ensemble max_pairwise_is_corr")
        if not 0.0 < ens["max_pairwise_is_corr"] <= 1.0:
            raise ValueError("stage2_ensemble max_pairwise_is_corr must be in (0, 1]")
        if ens.get("weighting") not in ("equal", "inverse_vol"):
            raise ValueError("stage2_ensemble weighting must be 'equal' or 'inverse_vol'")
        if "allow_family_shortfall_composite" in ens and not isinstance(
            ens["allow_family_shortfall_composite"], bool
        ):
            raise ValueError("stage2_ensemble allow_family_shortfall_composite must be a bool")
        if ens.get("leg_basis", "is_passed") not in ("is_passed", "clean_signal"):
            raise ValueError("stage2_ensemble leg_basis must be 'is_passed' or 'clean_signal'")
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


BURNED_WINDOWS_REGISTRY = "tournament/top40-v64/private/burned_windows.json"


def sealed_window_freshness(design, registry_path=None):
    """Pass-2 hardened: refuse to seal or reveal on ranges a prior edition already opened OR on
    ranges the organizer has been watching in paper (never 'unseen confirmation' if we saw it).

    Fail-closed and actionable: a missing registry raises; a burned entry without an end names
    itself; malformed calendar entries name themselves. Overlap is half-open [start, end).
    """
    import json as _json
    from datetime import datetime, timezone
    from pathlib import Path as _P

    from .runtime import ROOT
    from .qualification import BURNED_REGISTRY

    path = _P(registry_path) if registry_path else ROOT / BURNED_REGISTRY
    if not path.is_file():
        raise ValueError(f"burned-window registry missing at {path}; cannot prove freshness")
    reg = _json.loads(path.read_text())

    def _ts(v, what):
        try:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"burned-window registry: bad timestamp {v!r} for {what}") from exc
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    now = datetime.now(timezone.utc)
    cal = design.get("calendar")
    if not isinstance(cal, dict):
        raise ValueError("design.calendar must be a dict to check sealed-window freshness")
    evidence_class = ((design.get("data") or {}).get("evidence_class") or "")
    knowledge_horizon = None
    if evidence_class == "forward":
        # V64 forward-only law: contamination is knowledge that existed BEFORE the criteria were
        # frozen — post-freeze observation of a locked gate cannot move it. Knowledge intervals are
        # clamped to the latest criteria freeze stamp, and the window itself may not have existed
        # at freeze time. This check is stable under re-runs years later (reveal-time re-grades
        # must not fail because time simply passed).
        stamps = []
        for block in ("regimes", "generalization"):
            v = (design.get(block) or {}).get("frozen_at")
            if v:
                stamps.append(_ts(v, f"{block}.frozen_at"))
        if design.get("state") != "frozen":
            # The freeze-stamp demand is a FREEZE-TIME law: a draft cannot carry frozen_at by
            # construction (and draft_validation tests the function on unfrozen fixtures). At
            # draft stage the horizon clamp is simply inactive — validate_design(require_frozen)
            # and the ladder certificate re-run this on the frozen design, where the stamp is
            # mandatory. The phase-existence and burned-registry overlap tests below still run.
            knowledge_horizon = None
        elif not stamps:
            raise ValueError(
                "forward evidence: the design and every criteria block must carry frozen_at "
                "before the sealed window can be certified unseen")
        else:
            knowledge_horizon = max(stamps)
    for phase in ("holdout", "catchup"):
        # pass-3 LOW: a design missing either sealed phase has NOTHING to certify the ladder on.
        if cal.get(phase) is None:
            raise ValueError(f"design.calendar.{phase} is required for the sealed-window gate")
    def _entry_span(b, source):
        if not isinstance(b, dict):
            raise ValueError(f"{source} entry {b!r} must be an object with name/start/end")
        name = b.get("name") or "<unnamed>"
        if not b.get("start"):
            raise ValueError(f"{source} entry {name!r} lacks start")
        try:
            s = _ts(b["start"], f"{source}:{name}")
        except ValueError as exc:
            raise ValueError(f"{source} entry {name!r}: {exc}") from exc
        e = _ts(b["end"], f"{source}:{name}") if b.get("end") else None
        if e is not None and e <= s:
            # pass-3 MEDIUM: a reversed entry would silently neutralize the overlap test.
            raise ValueError(f"{source} entry {name!r} has end <= start; fix the registry")
        return name, s, e
    offenders = []
    for phase in ("holdout", "catchup"):
        win = cal[phase]
        if not isinstance(win, dict) or not win.get("start") or not win.get("end"):
            raise ValueError(f"design.calendar.{phase} must carry start and end for the freshness gate")
        a0, a1 = _ts(win["start"], f"calendar.{phase}"), _ts(win["end"], f"calendar.{phase}")
        if a1 <= a0:
            raise ValueError(f"design.calendar.{phase} has end <= start")
        if knowledge_horizon is not None and a0 <= knowledge_horizon:
            offenders.append(
                f"{phase} [{win['start']}..{win['end']}] starts at or before the criteria freeze — "
                "a forward gate window must not exist when the rules were written"
            )
        for b in reg.get("burned", []):
            name, b0, b1 = _entry_span(b, "burned")
            if b1 is None:
                raise ValueError(f"burned entry {name!r} lacks end; complete it before sealing")
            if knowledge_horizon is not None:
                if b0 >= knowledge_horizon:
                    continue  # opened only after the freeze: no pre-freeze knowledge
                b1 = min(b1, knowledge_horizon)
            if a0 < b1 and b0 < a1:
                offenders.append(
                    f"{phase} [{win['start']}..{win['end']}] overlaps BURNED {name} "
                    f"of {','.join(b.get('burned_by', ['?']))}"
                )
        for o in reg.get("organizer_observed_not_sealed", []):
            name, o0, o1 = _entry_span(o, "observed")
            if o1 is None:
                o1 = now  # open-ended: still being watched
            if knowledge_horizon is not None:
                if o0 >= knowledge_horizon:
                    continue  # watching began only after the freeze; the gate was already locked
                o1 = min(o1, knowledge_horizon)
            if o1 is not None and o1 <= o0:
                continue
            if a0 < o1 and o0 < a1:
                offenders.append(
                    f"{phase} [{win['start']}..{win['end']}] overlaps organizer-OBSERVED "
                    f"{name} — not unseen confirmation"
                )
    return offenders


def registry_generations(registry_path=None) -> set:
    """Generations that appear in the burned/observed registry — their sealed windows are REAL
    data; canaries may not rehearse over them (pass-3 F5)."""
    import json as _json
    from pathlib import Path as _P
    from .qualification import BURNED_REGISTRY
    from .runtime import ROOT
    path = _P(registry_path) if registry_path else ROOT / BURNED_REGISTRY
    if not path.is_file():
        return set()
    try:
        reg = _json.loads(path.read_text())
    except _json.JSONDecodeError as exc:
        raise ValueError(f"burned-window registry is not valid JSON ({path}): {exc}") from exc
    if not isinstance(reg, dict):
        raise ValueError(f"burned-window registry must be a JSON object ({path})")
    for key in ("burned", "organizer_observed_not_sealed"):
        for i, e in enumerate(reg.get(key) or []):
            if not isinstance(e, dict):
                raise ValueError(f"burned-window registry entry {key}[{i}] is not an object")
    return {e.get("generation") for key in ("burned", "organizer_observed_not_sealed")
            for e in reg.get(key, []) if e.get("generation")}


def sealed_window_authority(design, registry_path=None):
    """Single entry both real seals and canaries consult. Real designs must avoid burned and
    observed ranges outright; a SYNTHETIC canary is exempt from freshness ONLY while it runs a
    fixture generation — pointing a canary at a registry generation's real burned windows to
    skip the gate is itself a violation (pass-4 F5)."""
    evidence_class = ((design.get("data") or {}).get("evidence_class") or "")
    if evidence_class == "synthetic":
        gen = (design.get("data") or {}).get("identity")
        # pass-5 F2: an anonymous canary (no pinned data identity) is not checkable at all —
        # require the fixture identity, then pin it against the registry generations.
        if not isinstance(gen, str) or len(gen) != 64:
            raise ValueError("synthetic design must pin a 64-hex fixture data identity "
                             "(unpin­ned canaries cannot be proven fixture data)")
        if gen in registry_generations(registry_path):
            raise ValueError(
                "SYNTHETIC CANARY OVER REAL SEALED GENERATION — the synthetic exemption is for "
                "fixture calendars on fixture data, not for waiving burned-window gates with real "
                f"data ({gen[:12]} appears in the burned/observed registry)"
            )
        # pass-5 F2 (B3/B10): even a fresh-id canary may not MEASURE registry-listed ranges —
        # child generations of the same store and organizer-observed paper-forward tape are
        # still real, known outcomes. Fixture calendars (synthetic.py uses 2000-era dates) pass.
        return sealed_window_freshness(design, registry_path=registry_path)
    if evidence_class == "forward":
        # V64: a forward gate is certified by freshness at criteria-freeze, never by the
        # benchmark-reuse exemption; sealed_window_freshness applies the knowledge clamp.
        return sealed_window_freshness(design, registry_path=registry_path)
    disclosure = (design.get("calendar") or {}).get("reuse_disclosure")
    if isinstance(disclosure, dict) and disclosure.get("policy") == "fixed_cross_edition_benchmark":
        # Organizer-declared fixed benchmark (user law 2026-12-17): same division as V55-V57;
        # participant blindness is what the law protects, and validate_design caps the evidence
        # class at retrospective_screening. Registry entries stay burned — they are the ledger of
        # what the organizer already knows, not a bar on re-grading new blind books on it.
        if ((design.get("data") or {}).get("evidence_class") or "") != "retrospective_screening":
            raise ValueError("fixed_cross_edition_benchmark reuse requires evidence_class "
                             "retrospective_screening")
        return []
    return sealed_window_freshness(design, registry_path=registry_path)


def registry_contains(snapshot: dict, live: dict) -> list:
    """Pass-3 HIGH: the registry is append-only by law; a reveal must prove the LIVE registry
    still contains every burned/observed entry the seal was made against. Returns violations."""
    bad = []
    for key in ("burned", "organizer_observed_not_sealed"):
        by_name = {e.get("name"): e for e in (live or {}).get(key, []) if isinstance(e, dict)}
        for e in (snapshot or {}).get(key, []):
            cur = by_name.get(e.get("name"))
            if cur is None:
                bad.append(f"{key} entry {e.get('name')!r} was DELETED after the seal")
            elif (cur.get("start"), cur.get("end")) != (e.get("start"), e.get("end")):
                bad.append(f"{key} entry {e.get('name')!r} was REWRITTEN after the seal")
    return bad


def validate_design(value, *, require_frozen=False):
    value = copy.deepcopy(value)
    _keys(value, draft_design(), "V14 design")
    if value["schema"] != SCHEMA or value["edition"] != "top40-v64":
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
        raise ValueError("V64 requires its own Python 3.13, CPU18 and one numerical thread")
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
    # Organizer law (Roberto, 2026-12-21): every team runs the same 'auto' router route in every
    # edition. The frozen roster must therefore be uniformly 'auto'; concrete or mixed rosters are
    # refused. (This voids the original V64-B4 diversity proposal, which was organizer-side discretion
    # and was explicitly overruled before any participant was measured.)
    if frozen:
        models = {a["model"] for a in roster["assignments"]}
        if models != {"auto"}:
            raise ValueError(
                "organizer law: a frozen roster must use 'auto' for every team (uniform router route)"
            )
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
        _disc = calendar.pop("reuse_disclosure", None)  # validated right after the exact-keys check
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
        # Organizer law (2026-12-17): this lineage reuses ONE fixed data division across editions.
        # Integrity is participant blindness — the division's sealed phases must never appear in
        # any lane's visible data. The disclosure records that prior-edition outcomes are
        # organizer-known, which CAPS the evidence class at retrospective_screening; the hard
        # machine-enforced requirement stays: no future/sealed bars in participant surfaces.
        disc = _disc
        if disc is not None:
            calendar["reuse_disclosure"] = _disc
            _keys(disc, {"policy", "since_edition", "organizer_note"}, "calendar.reuse_disclosure")
            if disc["policy"] != "fixed_cross_edition_benchmark":
                raise ValueError("calendar.reuse_disclosure.policy must be fixed_cross_edition_benchmark")
            for _k in ("since_edition", "organizer_note"):
                if not isinstance(disc[_k], str) or not disc[_k].strip():
                    raise ValueError(f"calendar.reuse_disclosure.{_k} must be a non-empty string")
            if not isinstance(value.get("data"), dict) or \
                    value["data"].get("evidence_class") != "retrospective_screening":
                raise ValueError(
                    "reused benchmark windows cannot carry unseen-confirmation evidence: a design "
                    "with calendar.reuse_disclosure must declare evidence_class "
                    "retrospective_screening")
        _integer(calendar["label_horizon_days"], "label horizon")
        _integer(calendar["maturity_gap_days"], "maturity gap", minimum=0)
        if calendar["maturity_gap_days"] < calendar["label_horizon_days"]:
            raise ValueError("maturity gaps must cover the maximum label horizon")
        previous = None
        for name in ("training", "development", "holdout", "catchup"):
            start, end = interval(calendar[name])
            if name == "development" and calendar["development"] == calendar["training"]:
                # V64 wall geography: development may be declared as the visible slice
                # itself (exact equality with training). The maturity-gap law then applies
                # from the wall onward; every other pair keeps the strict ordering check.
                previous = end
                continue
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
            "forward",
            "synthetic",
        ):
            raise ValueError(
                "declare retrospective screening, unseen confirmation, forward or synthetic evidence"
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
        if calendar is not None:
            if data["evidence_class"] == "forward":
                # V64 forward-only law: the sealed phases are the promotion gate and MUST NOT
                # exist yet. Coverage may not reach into any sealed window — a sealed bar that
                # already exists is retrospective by construction, whatever the label says.
                if lo > interval(calendar["training"])[0]:
                    raise ValueError(
                        "forward evidence: data coverage must span the visible slice from its origin")
                sealed_lo = min(interval(calendar["holdout"])[0], interval(calendar["catchup"])[0])
                if hi > sealed_lo:
                    raise ValueError(
                        "forward evidence: every sealed phase must begin at or beyond the newest "
                        "available bar — covered sealed bars are retrospective by construction")
            elif lo > interval(calendar["training"])[0] or hi < interval(calendar["catchup"])[1]:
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
        _engine_fields = {field.name for field in dataclasses.fields(EngineConfig)}
        _engine_keys = set(execution["engine_config"])
        # V64-A5: account_reset_times is an OPTIONAL engine key (absent = continuous account).
        if _engine_keys not in (_engine_fields, _engine_fields - {"account_reset_times"}):
            raise ValueError(
                f"complete EngineConfig requires {sorted(_engine_fields)} "
                "(account_reset_times optional)"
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
        _expected_evaluation_keys = {
            "inference",
            "thresholds",
            "phase_gates",
            "holdout_consistency",
            "grouped_mean_inference",
            "folds",
            "stresses",
        }
        # V64-A5: account_policy is an OPTIONAL law (absent = continuous account, pre-V64 behavior).
        if "account_policy" in evaluation:
            _expected_evaluation_keys = _expected_evaluation_keys | {"account_policy"}
        _keys(
            evaluation,
            _expected_evaluation_keys,
            "evaluation",
        )
        _keys(
            evaluation["phase_gates"],
            {"development", "holdout", "catchup"},
            "phase-specific numerical gates",
        )
        for name, gate in evaluation["phase_gates"].items():
            # V64: a phase is gated either by the legacy absolute ladder ("absolute") or by the
            # regime-relative scorecard plus the cadence-honest block sign test ("regime_scorecard").
            # V53 measured the failure of the absolute model directly: an absolute Sharpe floor in a
            # window whose basket fell -65% tested the market, and a CI gate on ~52 weekly decisions
            # was unreachable arithmetic. Scorecard phases carry no point-Sharpe hurdle and no CI.
            base = {"minimum_net_sharpe", "require_inference"}
            # "model" is a V64 addition; gates that omit it keep their exact V53-era shape and are
            # judged by the legacy absolute ladder (shared fixture designs ride on this).
            model = gate.get("model", "absolute")
            expected = base | ({"model"} if "model" in gate else set())
            if model == "regime_scorecard":
                expected |= {"sign_test"}
            _keys(gate, expected, "phase gate")
            if model == "absolute":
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
            elif model == "regime_scorecard":
                if gate["minimum_net_sharpe"] is not None or gate["require_inference"]:
                    raise ValueError(
                        "scorecard phases forbid absolute Sharpe hurdles and CI inference"
                    )
                if not value.get("regimes"):
                    raise ValueError("scorecard phases require the frozen regimes classification")
                sign = gate["sign_test"]
                # R5-B: an optional "reference" selector ("absolute" default; "sleeve" counts a
                # block positive when the book beats its own vol-matched sleeve — see
                # generalization.block_sign_reliability).
                _expected_sign = {"block_weeks", "minimum_positive_fraction"}
                if "reference" in sign:
                    _expected_sign |= {"reference"}
                _keys(sign, _expected_sign, "block sign rule")
                _integer(sign["block_weeks"], "sign block weeks", minimum=4)
                _number(sign["minimum_positive_fraction"], "sign positive fraction")
                if "reference" in sign and sign["reference"] not in ("absolute", "sleeve"):
                    raise ValueError("sign_test reference must be 'absolute' or 'sleeve'")
                if not 0.5 < sign["minimum_positive_fraction"] <= 1.0:
                    raise ValueError("the block sign rule requires a majority-positive fraction")
            else:
                raise ValueError("phase gate model must be absolute or regime_scorecard")
        # V64-A5: optional per-phase account overlay reset law.
        account_policy = evaluation.get("account_policy")
        if account_policy is not None:
            _keys(account_policy, {"reset_per_phase", "phases"}, "evaluation account policy")
            if not isinstance(account_policy["reset_per_phase"], bool):
                raise ValueError("account_policy.reset_per_phase must be a bool")
            phases = account_policy["phases"]
            if not isinstance(phases, list) or not phases or set(phases) - {"development", "holdout", "catchup"}:
                raise ValueError("account_policy.phases must be a non-empty list of measured phases")
            if len(set(phases)) != len(phases):
                raise ValueError("account_policy.phases must be unique")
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
        required_t = set(THRESHOLDS)
        allowed_t = required_t | set(OPTIONAL_THRESHOLDS)
        if not isinstance(thresholds, dict) or not (required_t <= set(thresholds) <= allowed_t):
            raise ValueError(
                f"predeclared numerical thresholds require {sorted(required_t)} (optional: {sorted(OPTIONAL_THRESHOLDS)})"
            )
        for name in THRESHOLDS:
            _number(thresholds[name], name)
        for name in ("maximum_net_to_gross_ratio", "maximum_bear_fold_drawdown", "minimum_bear_fold_mean_sharpe"):
            if name in thresholds:
                _number(thresholds[name], name)
        if "bear_fold_ids" in thresholds:
            if not isinstance(thresholds["bear_fold_ids"], list) or not all(
                isinstance(x, str) and x for x in thresholds["bear_fold_ids"]
            ):
                raise ValueError("bear_fold_ids must be a list of nonempty fold id strings")
        # R5-B: the verdict-reference selectors are enums, not free text.
        for name in ("fold_reference", "underwater_reference"):
            if name in thresholds and thresholds[name] not in ("absolute", "sleeve"):
                raise ValueError(f"{name} must be 'absolute' or 'sleeve'")
        # V64-A6: hidden fold layers are deleted law; a design still naming them is refused with
        # an explicit reason (the names stay in OPTIONAL_THRESHOLDS only to produce this error).
        for gone in ("sealed_fold_ids", "research_fold_ids"):
            if gone in evaluation["thresholds"]:
                raise ValueError(
                    f"thresholds.{gone} is removed law: V64-A6 validates ALL folds transparently"
                )
        # V64: designated crisis folds are gated individually (no averaging with calm folds).
        if "crisis_fold_ids" in thresholds:
            if not isinstance(thresholds["crisis_fold_ids"], list) or not all(
                isinstance(x, str) and x for x in thresholds["crisis_fold_ids"]
            ):
                raise ValueError("crisis_fold_ids must be a list of nonempty fold id strings")
            fold_ids = {f["id"] for f in evaluation["folds"]}
            if not set(thresholds["crisis_fold_ids"]) <= fold_ids:
                raise ValueError("crisis_fold_ids must name declared folds")
        if "crisis_fold_maximum_drawdown" in thresholds:
            _number(thresholds["crisis_fold_maximum_drawdown"], "crisis_fold_maximum_drawdown")
            if not 0 < thresholds["crisis_fold_maximum_drawdown"] <= 1:
                raise ValueError("crisis_fold_maximum_drawdown must be a fraction in (0,1]")
        # V64 crisis-fold law (pre-freeze redesign): a designated crisis fold is judged at
        # per-fold survival rigor — gates, hourly drawdown budget AND an explicit maximum
        # loss per crisis fold. The loss budget is REQUIRED whenever crisis folds are
        # declared: an implicit default would let the wall drift silently between editions.
        if thresholds.get("crisis_fold_ids"):
            if "crisis_fold_maximum_loss" not in thresholds:
                raise ValueError(
                    "crisis_fold_ids requires an explicit crisis_fold_maximum_loss budget"
                )
            _number(thresholds["crisis_fold_maximum_loss"], "crisis_fold_maximum_loss")
            if not 0 < thresholds["crisis_fold_maximum_loss"] <= 0.25:
                raise ValueError("crisis_fold_maximum_loss must be a fraction in (0,0.25]")
            # Pass-2 F4: per-fold floors alone admit a book that bleeds up to the floor in
            # EVERY collapse fold (compounding past −6% across the crisis set while mean-
            # Sharpe stays ≥0 under variance drag). The crisis SET gets its own compounded
            # budget — survival is judged per fold AND in aggregate, no averaging escape.
            if "crisis_set_maximum_loss" not in thresholds:
                raise ValueError(
                    "crisis_fold_ids requires an explicit crisis_set_maximum_loss budget"
                )
            _number(thresholds["crisis_set_maximum_loss"], "crisis_set_maximum_loss")
            if not 0 < thresholds["crisis_set_maximum_loss"] <= 0.5:
                raise ValueError("crisis_set_maximum_loss must be a fraction in (0,0.5]")
            if thresholds["crisis_set_maximum_loss"] < thresholds["crisis_fold_maximum_loss"]:
                raise ValueError(
                    "crisis_set_maximum_loss must be >= the per-fold budget (one fold at its "
                    "own bound may not vacate the set wall)"
                )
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
        # V64-B (organizer ruling 2026-12-20, pre-freeze): the positive-fold profitability bar is
        # cost-aware. Base floor binds the base-cost scenario; the stress floor binds doubled-cost
        # scenarios (cost-scenario ROBUSTNESS is retained — every fold must still be individually
        # risk-legal, and the stress floor never defaults above the base floor).
        if "minimum_positive_fold_fraction_stress" in thresholds:
            stress = thresholds["minimum_positive_fold_fraction_stress"]
            if not isinstance(stress, (int, float)) or isinstance(stress, bool) or not 0 < stress <= 1:
                raise ValueError("minimum_positive_fold_fraction_stress must be a fraction in (0,1]")
            if stress > thresholds["minimum_positive_fold_fraction"]:
                raise ValueError(
                    "minimum_positive_fold_fraction_stress must not exceed the base floor"
                )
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
            if "layer" in fold:
                raise ValueError("fold layer stamps are removed law (V64-A6): every fold is part "
                                 "of the transparent validation layer")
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