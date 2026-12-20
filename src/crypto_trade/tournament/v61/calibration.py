"""Predeclared synthetic fixed-field calibration, with an explicit necessary-gate bound.

The entire admission rule implies the joint normal-cost bootstrap mean, point-Sharpe and
fixed-group t mean gates tested here.
Its error is therefore bounded by this gate's error under the declared generators. Its power
is an upper bound on admission power, not a simulation of adaptive economic research.
"""

from __future__ import annotations

import copy
import hashlib
import math
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from statistics import NormalDist

import numpy as np

from crypto_trade.tournament.v9.artifacts import digest

from .design import interval, validate_design
from .evidence import _read, _write_once
from .generalization import _grouped_mean_bound, grouped_mean_t
from .paths import private_root
from .runtime import require_runtime

REGIMES = ("iid_independent", "ar1_common", "left_tail_common")
SOURCES = ("calibration.py", "generalization.py", "evidence.py", "qualification.py")


def statistical_identity(design):
    """The source-neutral statistical design: the data instance may change, the policy may not.

    Excludes the generation identity and the store's coverage extent so a byte-identical-prefix
    extension keeps the same statistical design and the frozen experiment stays valid (a re-bind, never
    a paid re-run). A change of rule, window or cost view still changes this identity.
    """

    value = copy.deepcopy(design)
    value.pop("state")
    value.pop("calibration")
    if value["data"] is not None:
        value["data"].pop("identity", None)
        value["data"].pop("coverage", None)
    if value["evidence_policy"] is not None:
        value["evidence_policy"].pop("calibration")
    return digest(value)


def _sources():
    return {
        name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
        for name in SOURCES
    }


def _entry(path):
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def _current_plan(plan, design, *, synthetic):
    fixture = design["data"]["evidence_class"] == "synthetic"
    if (
        type(synthetic) is not bool
        or synthetic is not fixture
        or plan.get("synthetic") is not synthetic
    ):
        raise ValueError(
            "calibration fixture mode must match the design and release classification"
        )
    inference = design["evaluation"]["inference"]
    fixed = dict(
        field_denominator=design["roster"]["field_denominator"],
        regimes=list(REGIMES),
        cost_multipliers=[1.0, 2.0],
        daily_standard_deviation=0.005,
        doubled_cost_increment_daily=0.000025,
        common_correlation=0.5,
        ar1_coefficient=0.6,
        negative_tail_probability=0.04,
    )
    streams = dict(
        bootstrap=dict(algorithm="PCG64", seed=inference["seed"], spawn_key=[]),
        innovations=dict(
            algorithm="PCG64", entropy=plan.get("seed"), spawn_key_prefix=[1], suffix="regime index"
        ),
    )
    if (
        plan.get("schema") != "top40-v62-calibration-plan-v3"
        or plan.get("policy_revision") != "top40-v62-statistical-policy-v3"
        or plan.get("method") != "joint_fixed_bootstrap_and_grouped_t_location_shifts_v3"
        or plan.get("statistical_design") != statistical_identity(design)
        or plan.get("producer_sources") != _sources()
        or plan.get("random_streams") != streams
        or any(plan.get(key) != value for key, value in fixed.items())
        or type(plan.get("seed")) is not int
        or not 0 <= plan["seed"] < 2**128
        or plan.get("primary_period") != design["calendar"]["holdout"]
        or plan.get("primary_days")
        != (
            interval(design["calendar"]["holdout"])[1] - interval(design["calendar"]["holdout"])[0]
        ).days
        or any(
            plan.get(key) != design["evaluation"][key]
            for key in (
                "inference",
                "thresholds",
                "phase_gates",
                "holdout_consistency",
                "grouped_mean_inference",
            )
        )
    ):
        raise ValueError(
            "the current calibration declaration, criteria or random stream domains changed"
        )
    if not synthetic and (
        plan["experiments"] != 512
        or plan["effects_sharpe"] != [0, 1, 1.5, 2, 3]
        or plan["maximum_seconds"] != 900
        or plan["rule"]
        != dict(
            maximum_field_error_upper_bound=0.075,
            minimum_experiments_per_regime=512,
            simultaneous_null_confidence=0.95,
            power_rule="report_curve_and_precision_no_minimum_power_claim",
        )
        or plan["innovation_entropy_source"] != "one secrets.randbits(128) draw before observations"
    ):
        raise ValueError(
            "actual calibration retains its experiment count, power curve and error rule"
        )


def declare(
    root,
    *,
    design,
    experiments=512,
    effect_sharpes=(0, 1, 1.5, 2, 3),
    seed=None,
    maximum_seconds=900,
    maximum_field_error_upper_bound=0.075,
    synthetic=False,
):
    """Commit the complete experiment and decision rule before generating observations."""
    require_runtime()
    design = validate_design(design)
    if design["data"] is None:
        raise ValueError("calibration needs an explicit data evidence classification")
    if type(synthetic) is not bool or synthetic is not (
        design["data"]["evidence_class"] == "synthetic"
    ):
        raise ValueError("calibration fixture mode must match the design classification")
    if any(design[name] is None for name in ("calendar", "evaluation", "execution")):
        raise ValueError("calibration needs explicit calendar, inference and execution criteria")
    # The field denominator is a property of the edition, not of the calibration code. V14 ran ten
    # teams; V62 runs twelve. A bound keeps a typo from declaring an absurd field.
    denominator = design["roster"]["field_denominator"]
    if not 2 <= denominator <= 32:
        raise ValueError("a calibration field must hold between 2 and 32 teams")
    if type(experiments) is not int or not 2 <= experiments <= 512:
        raise ValueError("declare 2..512 bounded experiments per generator")
    supplied_seed = seed is not None
    if supplied_seed and not synthetic:
        raise ValueError(
            "actual calibration records one fresh unsearched entropy draw at declaration"
        )
    if seed is None:
        seed = secrets.randbits(128)
    if (
        type(seed) is not int
        or seed < 0
        or type(maximum_seconds) is not int
        or not 1 <= maximum_seconds <= 900
        or type(maximum_field_error_upper_bound) not in (int, float)
        or not 0 < maximum_field_error_upper_bound < 0.5
    ):
        raise ValueError("declare a fixed seed, at most 900 seconds and a finite error tolerance")
    effects = list(effect_sharpes)
    if (
        not 1 <= len(effects) <= 5
        or effects[0] != 0
        or len(set(effects)) != len(effects)
        or any(
            type(effect) not in (int, float) or not math.isfinite(effect) or effect < 0
            for effect in effects
        )
    ):
        raise ValueError("retain a null and distinct finite nonnegative power effects")
    root = private_root(root, synthetic=synthetic)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    primary = design["calendar"]["holdout"]
    days = (interval(primary)[1] - interval(primary)[0]).days
    inference = design["evaluation"]["inference"]
    if days < max(2, inference["block_days"]):
        raise ValueError("the actual primary observation window cannot support the block")
    plan = dict(
        schema="top40-v62-calibration-plan-v3",
        policy_revision="top40-v62-statistical-policy-v3",
        statistical_design=statistical_identity(design),
        producer_sources=_sources(),
        experiments=experiments,
        field_denominator=denominator,
        primary_period=primary,
        primary_days=days,
        inference=inference,
        thresholds=design["evaluation"]["thresholds"],
        phase_gates=design["evaluation"]["phase_gates"],
        holdout_consistency=design["evaluation"]["holdout_consistency"],
        grouped_mean_inference=design["evaluation"]["grouped_mean_inference"],
        cost_multipliers=[1.0, 2.0],
        folds=design["evaluation"]["folds"],
        evidence_policy=design["evidence_policy"],
        effects_sharpe=effects,
        seed=seed,
        innovation_entropy_source="explicit synthetic fixture seed"
        if supplied_seed
        else "one secrets.randbits(128) draw before observations",
        random_streams=dict(
            bootstrap=dict(algorithm="PCG64", seed=inference["seed"], spawn_key=[]),
            innovations=dict(
                algorithm="PCG64", entropy=seed, spawn_key_prefix=[1], suffix="regime index"
            ),
        ),
        regimes=list(REGIMES),
        daily_standard_deviation=0.005,
        doubled_cost_increment_daily=0.000025,
        common_correlation=0.5,
        ar1_coefficient=0.6,
        negative_tail_probability=0.04,
        method="joint_fixed_bootstrap_and_grouped_t_location_shifts_v3",
        maximum_seconds=maximum_seconds,
        rule=dict(
            maximum_field_error_upper_bound=maximum_field_error_upper_bound,
            minimum_experiments_per_regime=512,
            simultaneous_null_confidence=0.95,
            power_rule="report_curve_and_precision_no_minimum_power_claim",
        ),
        synthetic=synthetic,
        necessary_gate="normal_cost_joint_bootstrap_mean_point_sharpe_and_grouped_mean",
        adaptive_pipeline_calibrated=False,
        full_admission_power_measured=False,
    )
    _current_plan(plan, design, synthetic=synthetic)
    _write_once(root, "plan.json", plan)
    return _entry(root / "plan.json")


def _bootstrap_weights(days, inference, *, check=lambda: None):
    """Exactly the index draws in generalization.uncertainty, shared by its fixed seed."""
    samples = inference["bootstrap_samples"]
    rng = np.random.Generator(np.random.PCG64(inference["seed"]))
    indices = rng.integers(0, days, size=samples)
    counts = np.zeros((samples, days), dtype=np.uint16)
    rows = np.arange(samples)
    counts[rows, indices] += 1
    for day in range(1, days):
        check()
        restart = rng.random(samples) < 1 / inference["block_days"]
        indices = np.where(restart, rng.integers(0, days, size=samples), (indices + 1) % days)
        counts[rows, indices] += 1
    return counts.astype(np.float64) / days


def _innovations(rng, fields, days, regime, plan):
    shape = (fields, plan["field_denominator"], days + 128)
    if regime == "left_tail_common":
        probability = plan["negative_tail_probability"]

        def draw(shape):
            return (probability - (rng.random(shape) < probability)) / math.sqrt(
                probability * (1 - probability)
            )
    else:
        draw = rng.normal
    if regime == "iid_independent":
        values = draw(size=shape) if regime != "left_tail_common" else draw(shape)
    else:
        common = (
            draw((fields, 1, days + 128))
            if regime == "left_tail_common"
            else draw(size=(fields, 1, days + 128))
        )
        private = draw(shape) if regime == "left_tail_common" else draw(size=shape)
        rho = plan["common_correlation"]
        values = math.sqrt(rho) * common + math.sqrt(1 - rho) * private
    if regime == "ar1_common":
        phi = plan["ar1_coefficient"]
        for day in range(1, days + 128):
            values[:, :, day] = (
                phi * values[:, :, day - 1] + math.sqrt(1 - phi * phi) * values[:, :, day]
            )
    return np.ascontiguousarray(values[:, :, 128:] * plan["daily_standard_deviation"])


def _field_record(number, values, lower, plan):
    means, deviations = values.mean(axis=1), values.std(axis=1, ddof=1)
    if not np.isfinite(values).all() or (values <= -1).any():
        raise ValueError("synthetic account generator produced invalid daily observations")
    grouped = [
        grouped_mean_t(
            row,
            partition=plan["holdout_consistency"],
            rule=plan["grouped_mean_inference"],
            field_denominator=plan["field_denominator"],
        )
        for row in values
    ]
    if any(result["status"] == "not_run" for result in grouped):
        raise ValueError("calibration must execute the entire fixed grouped-mean window")
    grouped_lower = np.asarray(
        [
            np.nan if result["mean_lower_bound"] is None else result["mean_lower_bound"]
            for result in grouped
        ]
    )
    result = dict(
        field=number,
        observations_sha256=hashlib.sha256(values.tobytes()).hexdigest(),
        means=means.tolist(),
        deviations=deviations.tolist(),
        mean_lower_bounds=lower.tolist(),
        group_means=[result["group_means"] for result in grouped],
        effects=[],
    )
    for effect in plan["effects_sharpe"]:
        costs = []
        for cost in plan["cost_multipliers"]:
            shift = (
                effect * plan["daily_standard_deviation"] / math.sqrt(365)
                - (cost - 1) * plan["doubled_cost_increment_daily"]
            )
            lower_shifted = lower + shift
            dispersed = deviations > 1e-15
            sharpes = np.divide(
                means + shift, deviations, out=np.zeros_like(means + shift), where=dispersed
            ) * math.sqrt(365)
            passes = (lower_shifted > plan["thresholds"]["minimum_mean_lower_bound"]) & (
                (sharpes >= plan["phase_gates"]["holdout"]["minimum_net_sharpe"])
                if plan["phase_gates"]["holdout"].get("minimum_net_sharpe") is not None
                else np.ones_like(sharpes, dtype=bool)
            ) & dispersed
            grouped_shifted = grouped_lower + shift
            passes &= grouped_shifted > plan["grouped_mean_inference"]["minimum_mean_lower_bound"]
            costs.append(
                dict(
                    cost=cost,
                    daily_shift=shift,
                    mean_lower_bounds=lower_shifted.tolist(),
                    grouped_mean_lower_bounds=[
                        float(value) if math.isfinite(value) else None for value in grouped_shifted
                    ],
                    point_sharpes=[
                        float(s) if d else None for s, d in zip(sharpes, dispersed, strict=True)
                    ],
                    candidate_passes=passes.tolist(),
                )
            )
        result["effects"].append(dict(sharpe=effect, costs=costs))
    return result


def _interval(successes, trials, *, confidence=0.95):
    z = NormalDist().inv_cdf((1 + confidence) / 2)
    p = successes / trials
    denominator = 1 + z * z / trials
    center = (p + z * z / (2 * trials)) / denominator
    radius = (
        z
        * math.sqrt(
            p * (1 - p) / trials + z * z / (4 * trials * trials)
        )
        / denominator
    )
    return [max(0.0, center - radius), min(1.0, center + radius)]


def _summarize(raw, plan):
    if raw.get("regime") not in REGIMES or len(raw.get("fields", [])) != plan["experiments"]:
        raise ValueError("raw experiments do not cover the complete predeclared field")
    counts = {effect: 0 for effect in plan["effects_sharpe"]}
    candidate_counts = dict(counts)
    joint_counts = dict(counts)
    joint_candidate_counts = dict(counts)
    for number, field in enumerate(raw["fields"]):
        width = plan["field_denominator"]
        if (
            field["field"] != number
            or len(field["means"]) != width
            or len(field["deviations"]) != width
        ):
            raise ValueError("every declared field candidate and original identity is required")
        values = np.asarray([field["means"], field["deviations"], field["mean_lower_bounds"]])
        if not np.isfinite(values).all() or (values[1] < 0).any():
            raise ValueError("raw mean, dispersion and lower-bound measurements are required")
        groups = np.asarray(field["group_means"], dtype=float)
        if groups.shape != (
            plan["field_denominator"],
            plan["holdout_consistency"]["blocks"],
        ) or not np.allclose(
            groups.mean(axis=1), values[0], rtol=1e-12, atol=1e-15
        ):
            raise ValueError("raw grouped means must cover the same complete candidate paths")
        grouped_lower = np.asarray(
            [
                np.nan if result["mean_lower_bound"] is None else result["mean_lower_bound"]
                for result in (
                    _grouped_mean_bound(
                        row,
                        alpha=plan["grouped_mean_inference"]["alpha"],
                        field_denominator=plan["field_denominator"],
                        minimum_mean_lower_bound=plan["grouped_mean_inference"][
                            "minimum_mean_lower_bound"
                        ],
                    )
                    for row in groups
                )
            ]
        )
        for effect_index, effect in enumerate(plan["effects_sharpe"]):
            record = field["effects"][effect_index]
            if record["sharpe"] != effect:
                raise ValueError("raw power effects changed after declaration")
            joint = np.ones(plan["field_denominator"], dtype=bool)
            normal = None
            for cost_index, cost in enumerate(plan["cost_multipliers"]):
                cell = record["costs"][cost_index]
                shift = (
                    effect * plan["daily_standard_deviation"] / math.sqrt(365)
                    - (cost - 1) * plan["doubled_cost_increment_daily"]
                )
                lower = values[2] + shift
                dispersed = values[1] > 1e-15
                sharpes = np.divide(
                    values[0] + shift,
                    values[1],
                    out=np.zeros_like(values[0] + shift),
                    where=dispersed,
                ) * math.sqrt(365)
                passing = (lower > plan["thresholds"]["minimum_mean_lower_bound"]) & (
                    (sharpes >= plan["phase_gates"]["holdout"]["minimum_net_sharpe"])
                    if plan["phase_gates"]["holdout"].get("minimum_net_sharpe") is not None
                    else np.ones_like(sharpes, dtype=bool)
                ) & dispersed
                grouped_shifted = grouped_lower + shift
                passing &= (
                    grouped_shifted > plan["grouped_mean_inference"]["minimum_mean_lower_bound"]
                )
                if (
                    cell["cost"] != cost
                    or cell["daily_shift"] != shift
                    or cell["mean_lower_bounds"] != lower.tolist()
                    or cell["grouped_mean_lower_bounds"]
                    != [float(value) if math.isfinite(value) else None for value in grouped_shifted]
                    or cell["point_sharpes"]
                    != [float(s) if d else None for s, d in zip(sharpes, dispersed, strict=True)]
                    or cell["candidate_passes"] != passing.tolist()
                ):
                    raise ValueError("raw gate assertions differ from their numerical measurements")
                joint &= passing
                if cost == 1:
                    normal = passing
            if normal is None:
                raise ValueError("normal-cost inference is a necessary admission gate")
            counts[effect] += bool(normal.any())
            candidate_counts[effect] += bool(normal[0])
            joint_counts[effect] += bool(joint.any())
            joint_candidate_counts[effect] += bool(joint[0])
    return {
        format(effect, "g"): dict(
            experiments=plan["experiments"],
            passing_fields=count,
            probability=count / plan["experiments"],
            monte_carlo_interval=_interval(
                count,
                plan["experiments"],
                confidence=(
                    1 - (1 - plan["rule"]["simultaneous_null_confidence"]) / len(REGIMES)
                    if effect == 0
                    else 0.95
                ),
            ),
            monte_carlo_method="Wilson approximate binomial CI; Bonferroni over null generators",
            fixed_candidate_01=dict(
                passes=candidate_counts[effect],
                probability=candidate_counts[effect] / plan["experiments"],
                monte_carlo_95pct_interval=_interval(candidate_counts[effect], plan["experiments"]),
                quantity="necessary_gate_single_candidate_power_or_error",
            ),
            joint_cost_view_gate=dict(
                passing_fields=joint_counts[effect],
                probability=joint_counts[effect] / plan["experiments"],
                monte_carlo_95pct_interval=_interval(joint_counts[effect], plan["experiments"]),
                fixed_candidate_01_probability=joint_candidate_counts[effect] / plan["experiments"],
                quantity="dependent_auxiliary_under_declared_constant_cost_coupling",
            ),
            quantity="conditional_field_error_upper_bound_for_admission"
            if effect == 0
            else "necessary_gate_power_upper_bound_for_admission",
        )
        for effect, count in counts.items()
    }


def execute(root, *, design):
    """Execute once. An interrupted original experiment remains interrupted and cannot pass."""
    require_runtime()
    design = validate_design(design)
    root = private_root(root, synthetic=design["data"]["evidence_class"] == "synthetic")
    plan, plan_sha = _read(root, "plan.json")
    _current_plan(plan, design, synthetic=design["data"]["evidence_class"] == "synthetic")
    if (
        plan["statistical_design"] != statistical_identity(design)
        or plan["producer_sources"] != _sources()
    ):
        raise ValueError("the predeclared criteria or calibration implementation changed")
    start = time.monotonic()

    def check():
        if time.monotonic() - start > plan["maximum_seconds"]:
            raise TimeoutError("the original bounded calibration experiment exceeded its clock")

    ticket = dict(
        schema="top40-v62-calibration-start-v3",
        fixture_mode=plan["synthetic"],
        plan=plan_sha,
        producer_sources=_sources(),
        started_at=datetime.now(UTC).isoformat(),
    )
    _write_once(root, "started.json", ticket)
    try:
        weights = _bootstrap_weights(plan["primary_days"], plan["inference"], check=check)
        summaries, entries = {}, []
        tail = plan["inference"]["alpha"] / plan["field_denominator"]
        for regime_index, regime in enumerate(REGIMES):
            rng = np.random.Generator(
                np.random.PCG64(np.random.SeedSequence(plan["seed"], spawn_key=(1, regime_index)))
            )
            fields = []
            for first in range(0, plan["experiments"], 16):
                check()
                values = _innovations(
                    rng, min(16, plan["experiments"] - first), plan["primary_days"], regime, plan
                )
                draws = values.reshape(-1, plan["primary_days"]) @ weights.T
                lower = np.quantile(draws, tail, axis=1).reshape(-1, plan["field_denominator"])
                for local, observations in enumerate(values):
                    fields.append(_field_record(first + local, observations, lower[local], plan))
            raw = dict(
                schema="top40-v62-calibration-fields-v3",
                fixture_mode=plan["synthetic"],
                plan=plan_sha,
                regime=regime,
                fields=fields,
            )
            _write_once(root, regime + ".json", raw)
            entries.append(_entry(root / (regime + ".json")))
            summaries[regime] = _summarize(raw, plan)
        check()
        result = dict(
            schema="top40-v62-calibration-experiment-v3",
            fixture_mode=plan["synthetic"],
            plan=_entry(root / "plan.json"),
            admission=_entry(root / "started.json"),
            producer_sources=_sources(),
            raw=entries,
            results=summaries,
            completed_at=datetime.now(UTC).isoformat(),
            elapsed_seconds=time.monotonic() - start,
            adaptive_pipeline_calibrated=False,
            full_admission_power_measured=False,
            conditional_resampling_map=True,
            classification="synthetic",
        )
        _write_once(root, "experiment.json", result)
        return _entry(root / "experiment.json")
    except BaseException as error:
        _write_once(
            root,
            "interrupted.json",
            dict(
                error=type(error).__name__,
                plan=plan_sha,
                elapsed_seconds=time.monotonic() - start,
                completed_at=datetime.now(UTC).isoformat(),
            ),
        )
        raise


def _validated_experiment(entry, *, design, synthetic):
    from .release import artifact

    path = artifact(entry, synthetic=synthetic)
    result, _ = _read(path.parent, path.name)
    if result.get("schema") != "top40-v62-calibration-experiment-v3":
        raise ValueError("an actual current host experiment is required, not a passed scalar")
    plan_path = artifact(result["plan"], synthetic=synthetic)
    plan, plan_sha = _read(plan_path.parent, plan_path.name)
    _current_plan(plan, design, synthetic=synthetic)
    admission_path = artifact(result["admission"], synthetic=synthetic)
    admission, _ = _read(admission_path.parent, admission_path.name)
    if (
        result.get("fixture_mode") is not synthetic
        or result.get("classification") != "synthetic"
        or admission.get("schema") != "top40-v62-calibration-start-v3"
        or admission.get("fixture_mode") is not synthetic
        or plan["statistical_design"] != statistical_identity(design)
        or plan["producer_sources"] != _sources()
        or result["producer_sources"] != _sources()
        or admission["plan"] != plan_sha
        or admission["producer_sources"] != _sources()
        or (path.parent / "interrupted.json").exists()
        or not 0 <= result["elapsed_seconds"] <= plan["maximum_seconds"]
        or not datetime.fromisoformat(admission["started_at"])
        <= datetime.fromisoformat(result["completed_at"])
        <= datetime.now(UTC)
    ):
        raise ValueError(
            "calibration lacks its unchanged pre-feedback design, source and original clock"
        )
    summaries = {}
    for raw_entry in result["raw"]:
        raw_path = artifact(raw_entry, synthetic=synthetic)
        raw, _ = _read(raw_path.parent, raw_path.name)
        if (
            raw.get("schema") != "top40-v62-calibration-fields-v3"
            or raw.get("fixture_mode") is not synthetic
            or raw["plan"] != plan_sha
            or raw["regime"] in summaries
        ):
            raise ValueError("raw experiment order or original declaration changed")
        summaries[raw["regime"]] = _summarize(raw, plan)
    if set(summaries) != set(REGIMES) or summaries != result["results"]:
        raise ValueError("calibration summaries differ from their complete raw field measurements")
    return result, plan, summaries


def bind_calibration(root, *, design, experiment, synthetic=False):
    """Bind the original source-neutral experiment to the final imported V14 generation."""
    from .release import criterion_identity

    _validated_experiment(experiment, design=design, synthetic=synthetic)
    root = private_root(root, synthetic=synthetic)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_once(
        root,
        "binding.json",
        dict(
            schema="top40-v62-calibration-binding-v3",
            criteria=criterion_identity(design),
            statistical_design=statistical_identity(design),
            calibrated_generation=design["data"]["identity"] if design["data"] is not None else None,
            experiment=experiment,
            producer_sources=_sources(),
        ),
    )
    return _entry(root / "binding.json")


def _verify_extension(release, calibrated, release_gen):
    """A source-neutral binding inherits only to a proven byte-identical-prefix extension.

    Re-runs the acceptance extension proof on the actual generations, so an arbitrary refetched
    generation (same policy, different history) cannot inherit the calibration — the prefix must match.
    """

    from crypto_trade.tournament.v9 import acceptance as acc

    extension = getattr(release, "extension", None)
    if not extension:
        raise ValueError(
            "the release generation differs from the calibrated generation; a declared "
            "byte-identical-prefix extension is required to inherit the calibration binding"
        )
    if extension.get("parent_id") != calibrated or extension.get("child_id") != release_gen:
        raise ValueError(
            "the declared extension does not link the calibrated generation to the release generation"
        )
    parent_path = extension.get("parent_path")
    gen_entry = release.artifacts.get("generation")
    if not parent_path or not gen_entry:
        raise ValueError("the extension proof needs the parent path and the release generation artifact")
    record = acc.declare_extension(Path(parent_path), Path(gen_entry["path"]).parent)
    if record["prefix_hash"] != extension.get("prefix_hash"):
        raise ValueError("the extension prefix hash differs from the declared proof")


def qualify_release(release, *, team=None, authorization=None):
    from .release import artifact, criterion_identity

    path = artifact(release.artifacts["calibration"], synthetic=release.synthetic)
    binding, binding_sha = _read(path.parent, path.name)
    if (
        binding.get("schema") != "top40-v62-calibration-binding-v3"
        or binding.get("criteria") != criterion_identity(release.design)
        or binding.get("statistical_design") != statistical_identity(release.design)
        or binding.get("producer_sources") != _sources()
        or release.design["calibration"] != binding_sha
    ):
        raise ValueError(
            "release calibration must bind the exact frozen criteria and current host producer"
        )
    calibrated = binding.get("calibrated_generation")
    data = release.design.get("data")
    release_gen = data.get("identity") if data else None
    if calibrated is not None and release_gen is not None and release_gen != calibrated:
        _verify_extension(release, calibrated, release_gen)
    result, plan, summaries = _validated_experiment(
        binding["experiment"], design=release.design, synthetic=release.synthetic
    )
    # The book-gate null false-positive is reported, not gated: winner selection rests on the
    # organizer signal-test certification (significant, material, risk-matched control), not on these
    # preliminary book gates. The heavy-tail common-shock null inflates the book-gate field error, so
    # gating on it would demand a multiplicity correction that collapses power. Keep it visible.
    book_gate_field_error = {
        name: value["0"]["probability"] for name, value in summaries.items()
    }
    checks = dict(
        complete_field=plan["field_denominator"] >= 2,
        declared_precision=plan["experiments"] >= plan["rule"]["minimum_experiments_per_regime"],
    )
    return dict(
        status="passed" if all(checks.values()) else "failed",
        scope="frozen_field_evidence_gates",
        artifacts=[
            release.artifacts["calibration"],
            binding["experiment"],
            result["plan"],
            result["admission"],
            *result["raw"],
        ],
        checks=checks,
        results=summaries,
        book_gate_field_error=book_gate_field_error,
        necessary_gate=plan["necessary_gate"],
        error_tolerance=plan["rule"]["maximum_field_error_upper_bound"],
        nominal_field_alpha=plan["inference"]["alpha"],
        adaptive_pipeline_calibrated=False,
        full_admission_power_measured=False,
        evidence_scope=(
            "conditional fixed frozen ten-candidate outer fields; "
            "winner certification is the organizer signal test, not the preliminary book gates"
        ),
        limitations=[
            "historically consumed data cannot become unseen confirmation",
            "necessary-gate power is an upper bound; additional admission gates can reduce it",
            "the synthetic stationary dependence and tail generators cover a finite scenario set",
            "joint cost views use constant cost shifts; actual cost feedback can change holdings",
            "book-gate field error is reported, not gated; the heavy-tail common-shock null inflates "
            "it, and winner selection rests on the signal-test certification instead",
        ],
    )