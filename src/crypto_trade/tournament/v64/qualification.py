"""One continuous causal V14 numerical route and durable, read-only reporting.

This route evaluates an organizer-owned frozen candidate. It never starts research, selects a
team, opens a reserve automatically, or deploys paper. The fixed stress registry produces
authenticated executable transformations; an attractive Sharpe cannot bypass missing evidence.
"""

from __future__ import annotations

import dataclasses
import fcntl
import gzip
import hashlib
import io
import json
import math
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import loaded
from crypto_trade.tournament.v9.artifacts import atomic_json, digest, snapshot_bundle
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.engine import EngineConfig
from crypto_trade.tournament.v9.snapshot import build_is_mount, verify_generation
from crypto_trade.tournament.v9.store import CausalStore

from .design import interval, utc, validate_design
from .generalization import (
    fold_gates,
    grouped_mean_t,
    holdout_consistency,
    invalid_decisions_allowed,
    numerical_gates,
    period_statistics,
)
from .paths import private_root
from .runtime import ROOT, require_runtime


# V64 I1 (amended after adversarial review): every src module — including mechanism
# attribution — stays INSIDE the engine digest, because the attribution panel feeds the
# mechanism_consistency gate: gate-input code must never be excludable from engine identity.
# The organizer TOOL stack (reveal/report scripts outside the decision engine) is instead
# sealed by its own digest, stamped onto every artifact it produces, disclosed on change,
# and never part of the release binding or the ledger context.
ORGANIZER_TOOL_FILES = (
    "tools/simple/holdout_field_v64.py",
    "tools/simple/deep_dive_v64.py",
    "tools/simple/measure_v64.py",
    "tools/simple/report_v64.py",
    "tools/simple/after_round_v64.py",
    "tools/simple/final_report_v64.py",
    "tools/build_v64_ensemble.py",
    "tools/build_v64_release.py",
    "tools/audit_v64_kit.py",
)


BURNED_REGISTRY = "tournament/top40-v64/private/burned_windows.json"


def _burned_registry_digest(registry_path=None):
    """SHA-256 of the burned-window registry file consulted at seal time (pass-2 HIGH-4)."""
    path = ROOT / (registry_path or BURNED_REGISTRY)
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def organizer_tools_digest():
    """Digest of the organizer reveal/report tool stack, stamped into every artifact."""
    files = {}
    for rel in ORGANIZER_TOOL_FILES:
        path = ROOT / rel
        if path.is_file():
            files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest(dict(files=files, python=sys.version))


def implementation_identity(*, worker=None, policy=None, include_organizer=False):
    """Frozen implementation (engine) digest over every src module + lockfile.

    With ``include_organizer=True`` the organizer tool stack is folded in for artifacts
    that must cite whole-machine reproducibility; the default engine digest NEVER changes
    due to a tool-only fix, because tools do not run inside lanes or gates.
    """
    root = ROOT / "src/crypto_trade"
    files = {
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*.py"))
    }
    if include_organizer:
        for rel in ORGANIZER_TOOL_FILES:
            path = ROOT / rel
            if path.is_file():
                files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    for name in ("uv.lock", "pyproject.toml"):
        files[name] = hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
    for name, expected in loaded.RECORDED.items():
        module = sys.modules.get(name)
        path = getattr(module, "__file__", None)
        if path and hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected:
            raise ValueError("loaded implementation differs from disk: " + name)
    if worker is not None:
        sdk = worker.sdk_parent / worker.sdk_package
        files["worker_sdk"] = digest(
            {
                str(path.relative_to(sdk)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(sdk.rglob("*.py"))
            }
        )
        files["worker_settings"] = digest(
            dict(
                python=str(worker.python),
                sandbox=worker.sandbox,
                cpus=worker.cpus,
                sdk_package=worker.sdk_package,
            )
        )
    if policy is not None:
        files["execution_policy"] = digest(dataclasses.asdict(policy))
    return digest(
        dict(files=files, python=sys.version, executable=str(Path(sys.executable).resolve()))
    )


def _root(path, *, synthetic):
    return private_root(path, synthetic=synthetic)


def integrity_prefix_store(store, *, start, end, root, classification):
    """Share one verified immutable market prefix, never strategy/account/learned state."""
    from .evidence import _read, _write_once

    if classification not in ("synthetic", "actual_executed"):
        raise ValueError("declare the integrity-prefix execution class")
    synthetic = classification == "synthetic"
    root = private_root(root, synthetic=synthetic)
    base = Path(store.root).absolute()
    if synthetic:
        if base.resolve() != base or not any(
            base.is_relative_to(anchor)
            for anchor in (
                Path(tempfile.gettempdir()).resolve(),
                ROOT / "tournament/top40-v64/private/canaries",
            )
        ):
            raise ValueError("synthetic integrity prefixes require a generated temporary base")
    else:
        base = private_root(base)
        if not base.is_relative_to(ROOT / "data/top40v64"):
            raise ValueError("actual integrity prefixes require the independently copied V14 data")
    if store.kind != "generation" or store.transform is not None:
        raise ValueError("integrity prefixes require an untransformed immutable generation")
    verify_generation(base, expected_id=store.id)
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    cut = (start + (end - start) / 2).normalize()
    cut -= pd.Timedelta(days=cut.weekday())
    if cut <= start or not store.start < cut <= store.end:
        raise ValueError("integrity prefix needs its fixed causal cutoff inside data coverage")
    contract = dict(
        schema="top40-v64-integrity-prefix-cache-v1",
        data=store.id,
        cut=cut.isoformat(),
        classification=classification,
        producer=implementation_identity(),
    )
    key = digest(contract)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(
        root / (key + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    with os.fdopen(fd, "a") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("integrity cache lock cannot be aliased")
        fcntl.flock(lock, fcntl.LOCK_EX)
        relative = key + ".json"
        directory = private_root(root / key, synthetic=synthetic)
        if (root / relative).exists():
            record, _ = _read(root, relative)
            if any(record.get(name) != value for name, value in contract.items()):
                raise ValueError("immutable integrity-prefix contract changed")
            path = private_root(record["generation"], synthetic=synthetic)
            if path.parent != directory or path.name != "is-" + record["identity"]:
                raise ValueError("integrity prefix escaped its immutable cache cell")
            clipped = CausalStore.open(path, expected_id=record["identity"], kind="mount")
        else:
            directory.mkdir(exist_ok=True, mode=0o700)
            committed = list(directory.glob("is-*"))
            if len(committed) > 1:
                raise ValueError("integrity cache has conflicting committed prefixes")
            if committed:
                clipped = CausalStore.open(committed[0], kind="mount")
            else:
                upper_bytes = sum(item["bytes"] for item in store.manifest["files"].values())
                if shutil.disk_usage(root).free < upper_bytes + 5 * 1024**3:
                    raise ValueError(
                        "integrity prefix needs one bounded build and five GiB reserve"
                    )
                identity = build_is_mount(base, directory, cut=cut)
                clipped = CausalStore.open(
                    directory / ("is-" + identity), expected_id=identity, kind="mount"
                )
        if (
            clipped.manifest.get("parent") != store.id
            or clipped.cut != cut
            or clipped.start != store.start
            or clipped.end != cut
            or clipped.transform is not None
        ):
            raise ValueError(
                "cached integrity prefix differs from its original data or fixed cutoff"
            )
        if not (root / relative).exists():
            _write_once(
                root, relative, contract | dict(generation=str(clipped.root), identity=clipped.id)
            )
        return clipped


def _artifact(path, root):
    if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("numerical artifacts require regular single-link real files")
    format_ = (
        "csv_utf8_gzip"
        if path.name.endswith(".csv.gz")
        else "csv_utf8"
        if path.suffix == ".csv"
        else "json_utf8"
        if path.suffix == ".json"
        else "source_utf8"
        if path.suffix == ".py"
        else "binary"
    )
    return dict(
        path=str(path.relative_to(root)),
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        bytes=path.stat().st_size,
        format=format_,
    )


def read_frame(directory, label, **options):
    """Read one lossless host frame; two competing representations are never accepted."""
    if not isinstance(label, str) or Path(label).name != label:
        raise ValueError("an exact numerical frame name is required")
    directory = Path(directory)
    paths = [directory / (label + suffix) for suffix in (".csv", ".csv.gz")]
    existing = [path for path in paths if path.exists() or path.is_symlink()]
    if len(existing) != 1:
        raise ValueError("exactly one committed representation of each numerical frame is required")
    path = existing[0]
    _artifact(path, directory)
    options.setdefault("float_precision", "round_trip")
    return pd.read_csv(path, **options)


def _persist_run(run, root, name, *, config=None, compressed=False):
    if type(compressed) is not bool:
        raise TypeError("declare lossless numerical frame compression explicitly")
    directory = root / name
    directory.mkdir(mode=0o700)
    artifacts = []
    frames = [
        ("hourly_equity", run.simulation.hourly_equity),
        ("daily_returns", run.simulation.daily_returns),
        ("fills", run.simulation.fills),
        ("funding", run.simulation.funding),
        ("events", run.simulation.events),
        ("positions", run.simulation.weekly_positions),
        ("exposures", run.simulation.exposures),
        ("books", run.stream.to_frame()),
    ]
    if config is not None:
        breakdown = run.simulation.fills.copy()
        notional = breakdown.notional.abs()
        multiplier = run.simulation.cost_multiplier / 10_000
        breakdown["fee_amount"] = notional * config.fee_bps * multiplier
        breakdown["slippage_amount"] = notional * config.slippage_bps * multiplier
        breakdown["execution_surcharge_amount"] = (
            breakdown.cost - breakdown.fee_amount - breakdown.slippage_amount
        )
        if not math.isclose(
            float(breakdown.cost.sum()),
            float(
                breakdown[["fee_amount", "slippage_amount", "execution_surcharge_amount"]]
                .to_numpy()
                .sum()
            ),
            rel_tol=1e-12,
            abs_tol=1e-9,
        ):
            raise ValueError("fill fee/slippage/surcharge accounting failed")
        frames.append(("fill_cost_breakdown", breakdown))
    for label, frame in frames:
        target = directory / (label + (".csv.gz" if compressed else ".csv"))
        if compressed:
            with target.open("xb") as raw:
                with gzip.GzipFile(
                    fileobj=raw, mode="wb", filename="", mtime=0, compresslevel=1
                ) as zip_:
                    with io.TextIOWrapper(zip_, encoding="utf-8", newline="") as stream:
                        frame.to_csv(stream)
                raw.flush()
                os.fsync(raw.fileno())
        else:
            with target.open("x") as stream:
                frame.to_csv(stream)
                stream.flush()
                os.fsync(stream.fileno())
        target.chmod(0o400)
        artifacts.append(_artifact(target, root))
    for label, value in (
        ("final_account", run.simulation.final_state.to_json()),
        ("checkpoints", run.checkpoints),
    ):
        target = directory / (label + ".json")
        atomic_json(target, value)
        target.chmod(0o400)
        artifacts.append(_artifact(target, root))
    return artifacts


def evaluate_numerical(
    source,
    store,
    *,
    design,
    worker,
    root,
    configuration,
    classification,
    phase="development",
    policy=None,
    stress_runner=None,
    run_stresses=True,
    sleeve_family=None,
):
    """Run once per cost from the first training fold through the requested exclusive end.

    Replaying a longer phase starts at the same origin; its committed prefix is checked by
    verify_prefix(). A checkpoint alone cannot reconstruct arbitrary learned state.
    stress_runner(specification, run_arguments)->CoupledResult executes predeclared host shocks;
    it must use the supplied source/worker/origin and return every seam checkpoint.
    """
    require_runtime()
    design = validate_design(design, require_frozen=classification != "synthetic")
    if phase not in ("training", "development", "holdout", "catchup"):
        raise ValueError("unknown numerical evaluation phase")
    if classification not in ("synthetic", "actual_executed"):
        raise ValueError("declare actual or synthetic execution")
    if (classification == "synthetic") != (design["data"]["evidence_class"] == "synthetic"):
        raise ValueError("execution classification must match the frozen data evidence class")
    if store.id != design["data"]["identity"]:
        raise ValueError("numerical store differs from the frozen V14 data identity")
    if worker.configuration != configuration:
        raise ValueError("worker configuration differs from the frozen numerical configuration")
    from .policy import engine_policy

    expected_policy = engine_policy(design)
    if policy is None:
        policy = expected_policy
    elif policy != expected_policy:
        raise ValueError("runtime policy differs from the frozen V14 execution design")
    from .stress import execute_stress

    if stress_runner is not None and stress_runner is not execute_stress:
        raise ValueError("V14 stresses require the fixed coherent executor registry")
    calendar, evaluation = design["calendar"], design["evaluation"]
    # V64-A2: with two-tier mandates in the frozen design, a measured real book MUST carry its
    # sleeve family — silence would silently re-impose the rally law on exempt sleeves.
    if (design["regimes"] or {}).get("family_tiers") and classification == "actual_executed":
        from .templates import FAMILY_NAMES
        if sleeve_family not in FAMILY_NAMES:
            raise ValueError(
                "sleeve_family must name a frozen strategy family when the design tiers mandates"
            )
    origin = utc(evaluation["folds"][0]["start"])
    end = interval(calendar[phase])[1]
    if origin.weekday() != 0:
        raise ValueError("retained weekly coupled route requires a Monday account origin")
    embargo = max(7, calendar["label_horizon_days"])
    if calendar["maturity_gap_days"] != embargo:
        raise ValueError("the retained training ABI uses max(7,label horizon) embargo days")
    fit_start = interval(calendar["training"])[0]
    refit = design["execution"]["refit_weeks"]
    for fold in evaluation["folds"]:
        start = utc(fold["start"])
        if (
            utc(fold["fit_start"]) != fit_start
            or utc(fold["fit_end"]) != start - pd.Timedelta(days=embargo)
            or (start - origin).days % (7 * refit)
        ):
            raise ValueError("fold fitting cutoffs must match the actual causal refit route")
    root = _root(root, synthetic=classification == "synthetic")
    if root.exists() and any(root.iterdir()):
        raise ValueError(
            "numerical evaluation requires a fresh output root; prior work is immutable"
        )
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    bundle, snapshot = snapshot_bundle(source, root / "bundles", configuration)
    source_identity = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    binding = dict(
        design=digest(design),
        source=source_identity,
        configuration=digest(configuration),
        data=store.id,
        implementation=implementation_identity(worker=worker, policy=policy),
        # Pass-2 HIGH-1: the worker/policy-bound implementation digest is not comparable to a
        # bare call; seal the plain ENGINE digest alongside it so resume checks compare like-for-
        # like (an engine change moves BOTH fields; a worker-only change moves only implementation).
        engine=implementation_identity(),
        classification=classification,
    )
    atomic_json(
        root / "started.json",
        dict(
            schema="top40-v64-numerical-start-v1",
            binding=binding,
            phase=phase,
            started_at=pd.Timestamp.now(tz="UTC").isoformat(),
        ),
    )
    config = EngineConfig(**design["execution"]["engine_config"])
    # V64-A5: per-phase account overlay resets. The drawdown governor/halt earned inside one phase
    # must not zero the next (V61 F4.3: team-03/team-07 catchup books died pre-gate on holdout
    # carryover). Strategy state and holdings carry; only the risk overlay restarts.
    account_policy = design["evaluation"].get("account_policy") or {}
    if account_policy.get("reset_per_phase"):
        config = dataclasses.replace(
            config,
            account_reset_times=tuple(
                sorted(
                    {
                        interval(calendar[key])[0].isoformat()
                        for key in account_policy["phases"]
                        if interval(calendar[key])[0] <= end
                    }
                )
            ),
        )
    checkpoints = sorted(
        {
            stamp
            for stamp in (
                {
                    interval(calendar[key])[0]
                    for key in ("development", "holdout", "catchup")
                    if interval(calendar[key])[0] <= end
                }
                | {
                    interval(calendar[key])[1]
                    for key in ("training", "development", "holdout", "catchup")
                    if interval(calendar[key])[1] <= end
                }
            )
            # V64 wall geography: under the wall division development.start IS the generation
            # origin, which lies BEFORE the fold-origin replay window. A seam the run can never
            # reach is not an expected checkpoint; clamp the seam set to the replayed window
            # (legacy post-wall calendars are unaffected: their seams all sit inside it).
            if origin <= stamp <= end
        }
    )
    run_args = dict(
        start=origin,
        end=end,
        worker=worker,
        training_start=fit_start,
        warmup_start=interval(design["data"]["coverage"])[0],
        horizon_days=calendar["label_horizon_days"],
        refit_weeks=refit,
        config=config,
        checkpoint_times=checkpoints,
        failure_root=root / "dependency_failures",
    )
    if policy is not None:
        run_args["policy"] = policy
    reports, runs = {}, {}
    artifacts = [_artifact(snapshot, root), _artifact(root / "bundles" / (bundle + ".json"), root)]
    try:
        for multiplier in map(float, design["execution"]["cost_multipliers"]):
            name = "cost-" + str(multiplier)
            run = run_coupled(snapshot, store, cost_multiplier=multiplier, **run_args)
            runs[multiplier] = run
            artifacts.extend(
                _persist_run(
                    run, root, name, config=config, compressed=classification == "actual_executed"
                )
            )
            reports[name] = _report_run(
                run, design, origin, end, config.initial_equity, training_only=phase == "training"
            )
            # Beta needs the store, which _report_run does not receive. Attach it here, once per
            # scenario, covering the full path, every phase, fold and bridge in that report.
            _attach_market_beta(reports[name], run, store, design, sleeve_family)
            # V64-B2: own-decision rank-IC, diagnostic only (never a gate), cost-scenario local.
            from .rank_ic import weekly_rank_ic

            reports[name]["rank_ic"] = weekly_rank_ic(run, store)
            reports[name]["cost_multiplier"] = multiplier
        # V64 all-weather regime gates: judge the cost-1.0 book per regime over the frozen
        # evaluation scope. Only the measurement spanning the whole scope (catch-up, the continuous
        # full path) carries the regime verdict; shorter phases cannot see every regime window.
        regime_result = None
        if design.get("regimes") and phase != "training" and 1.0 in runs:
            from .regime_evaluation import evaluate_regimes, _scope_window

            _, scope_end = _scope_window(design)
            if end >= scope_end:
                daily = runs[1.0].simulation.daily_returns
                book_equity = (1.0 + daily).cumprod()
                net_exposure = float(
                    reports["cost-1.0"]["full_path"].get("maximum_absolute_net_exposure", 0.0)
                )
                declared_net_ratio = float(
                    reports["cost-1.0"]["full_path"].get("maximum_declared_net_exposure", 0.0)
                )
                regime_result = evaluate_regimes(
                    store,
                    design,
                    book_equity,
                    net_exposure=net_exposure,
                    declared_net_ratio=declared_net_ratio,
                    family=sleeve_family,
                )
        stresses = {}
        for specification in (evaluation["stresses"] if run_stresses else ()):
            arguments = dict(source=snapshot, store=store, cost_multiplier=2.0, **run_args)
            execution_root = root / ("stress-" + specification["id"]) / "execution"
            cache_root = (
                ROOT / "data/top40v64/stress-cache" if classification == "actual_executed" else None
            )
            outcome = execute_stress(
                specification,
                arguments,
                root=execution_root,
                binding=binding,
                cache_root=cache_root,
                baseline=runs[2.0],
                invalid_share=evaluation["thresholds"]["maximum_invalid_decision_share"],
            )
            for artifact in sorted(execution_root.rglob("*")):
                if artifact.is_file():
                    artifacts.append(_artifact(artifact, root))
            if (
                outcome.receipt.get("binding") != binding
                or outcome.receipt.get("specification") != specification
            ):
                raise ValueError("stress execution receipt differs from its predeclared binding")
            if outcome.kind in ("fault_refusal", "not_run"):
                passed = (
                    outcome.kind == "fault_refusal"
                    and bool(outcome.checks)
                    and all(outcome.checks.values())
                )
                stresses[specification["id"]] = dict(
                    status="passed"
                    if passed
                    else "not_run"
                    if outcome.kind == "not_run"
                    else "failed",
                    evidence_kind=outcome.kind,
                    checks=outcome.checks,
                    receipt=outcome.receipt,
                    profit_required=False,
                )
                continue
            if outcome.kind != "market_run" or outcome.coupled is None:
                raise ValueError("unknown coherent stress execution result")
            stressed = outcome.coupled
            if stressed.simulation.final_state.time != end:
                raise ValueError("stress run changed the continuous evaluation end")
            expected_checkpoints = {stamp.isoformat() for stamp in checkpoints}
            if not expected_checkpoints <= set(stressed.checkpoints):
                raise ValueError("stress run omitted full-account phase seam checkpoints")
            name = "stress-" + specification["id"]
            if Path(name).name != name:
                raise ValueError("stress identity cannot contain a path")
            stress_config = EngineConfig(**outcome.receipt["effective_engine_config"])
            artifacts.extend(
                _persist_run(
                    stressed,
                    root,
                    name + "/path",
                    config=stress_config,
                    compressed=classification == "actual_executed",
                )
            )
            result = _report_run(stressed, design, origin, end, config.initial_equity)
            full = result["full_path"]
            episode_dd = None
            if specification.get("family") == "execution_liquidity":
                window = _el_damage_window(specification, origin, end)
                episode_dd = None if window is None else _episode_drawdown(
                    stressed, window[0], window[1]
                )
                result["episode_path"] = dict(
                    start=None if window is None else window[0].isoformat(),
                    end=None if window is None else window[1].isoformat(),
                    maximum_hourly_drawdown=episode_dd,
                )
                damage_dd = episode_dd
            else:
                damage_dd = full["maximum_hourly_drawdown"]
            checks = dict(
                bounded_drawdown=damage_dd is not None
                and damage_dd <= specification["maximum_drawdown"],
                bounded_loss=full["net_return"] >= -specification["maximum_loss"],
                valid_decisions=invalid_decisions_allowed(
                    full, design["evaluation"]["thresholds"]
                ),
                complete_account=not stressed.simulation.final_state.ruined,
                actual_executor_behavior=bool(outcome.checks) and all(outcome.checks.values()),
            )
            stresses[specification["id"]] = dict(
                status="passed" if all(checks.values()) else "failed",
                specification=specification,
                checks=checks,
                measurements=result,
                evidence_kind=outcome.kind,
                receipt=outcome.receipt,
                profit_required=False,
            )
        if hashlib.sha256(snapshot.read_bytes()).hexdigest() != source_identity:
            raise ValueError("immutable numerical source changed")
        if implementation_identity(worker=worker, policy=policy) != binding["implementation"]:
            raise ValueError("numerical implementation or worker runtime changed during execution")
        numerical_passed = all(
            (report["generalization"] or {}).get("status") == "passed"
            for report in reports.values()
        ) and (regime_result is None or bool(regime_result["passed"]))
        stress_passed = all(value["status"] == "passed" for value in stresses.values())
        measured_failure = not numerical_passed or any(
            value["status"] == "failed" for value in stresses.values()
        )
        report = dict(
            schema="top40-v64-numerical-v1",
            binding=binding,
            phase=phase,
            bundle=bundle,
            period=dict(start=origin.isoformat(), end=end.isoformat()),
            timezone="UTC",
            end_exclusive=True,
            evidence_class=design["data"]["evidence_class"],
            scenarios=reports,
            stresses=stresses,
            regimes=regime_result,
            artifacts=artifacts,
            numerical_status=(
                "training_only"
                if phase == "training"
                else "failed"
                if measured_failure
                else "passed"
                if stress_passed
                else "not_run"
            ),
            coupled_cost_views_independent=False,
            continuous_accounts=True,
            execution_engine_abi=design["execution"]["engine_abi"],
            retained_account_governor_drawdown=0.15,
            research_authorized=False,
            launch_authority=False,
            statistical_eligibility=False,
            readiness_evidence=False,
        )
        report["identity"] = digest(report)
        atomic_json(root / "report.json", report)
        (root / "report.json").chmod(0o400)
        return report
    except BaseException as error:
        atomic_json(
            root / "failed.json",
            dict(
                schema="top40-v64-numerical-failure-v1",
                binding=binding,
                error_type=type(error).__name__,
                performance_complete=False,
                original_clock_preserved=True,
            ),
        )
        raise


def _attach_market_beta(report, run, store, design, sleeve_family=None):
    """Give every measured window its own beta to the equal-weight universe.

    V64-A2: the post-beta scorecard refresh re-grades `regime_scorecard` blocks through
    `phase_scorecard`, which is tier-aware, so the sleeve's family MUST travel with the beta
    refresh or a market-neutral sleeve would be re-graded against the directional rally law.
    """
    from .generalization import market_beta

    calendar = design["calendar"]
    windows = [("full_path", report.get("full_path"))]
    windows += [(name, block) for name, block in (report.get("phases") or {}).items()]
    windows += [(name, block) for name, block in (report.get("bridges") or {}).items()]
    windows += [(name, block) for name, block in (report.get("folds") or {}).items()]
    # V64 sealed-fold law: the sealed-region windows are graded exactly like the visible folds —
    # own beta, own gates, recomputed after beta — and they alone decide a wall-crossing verdict.
    windows += [(name, block) for name, block in (report.get("sealed_folds") or {}).items()]
    windows += [("sealed_path", report.get("sealed_path"))]
    daily = run.simulation.daily_returns
    # R5-B (organizer ruling 2026-12-26, option B): every graded window also carries the BASKET's
    # own outcome over the same window — its net return (the fold/block sleeve reference) and its
    # longest underwater streak (the relative-underwater reference). Both are measured from the
    # store at the call site, exactly like market_beta, so no participant-supplied number enters.
    from .regime_evaluation import basket_daily_equity
    from .generalization import sleeve_longest_underwater_hours

    basket_eq = basket_daily_equity(store)
    basket_daily = basket_eq.pct_change()
    for name, block in windows:
        if not isinstance(block, dict):
            continue
        period = block.get("period")
        if not period:
            continue
        block["market_beta"] = market_beta(daily, store, period=period)
        s, e = interval(period)
        head = basket_eq[(basket_eq.index >= s) & (basket_eq.index < e)]
        block["basket_net_return"] = (
            float(head.iloc[-1] / head.iloc[0] - 1.0) if len(head) >= 2 else None
        )
        block["basket_underwater_hours"] = sleeve_longest_underwater_hours(basket_eq, s, e)

    # The gates were computed inside _report_run, before beta existed. Recompute them for the
    # windows whose gates are already present, so a null beta cannot silently fail a book that is
    # in fact neutral.
    evaluation = design["evaluation"]
    thresholds = evaluation["thresholds"]
    full = report.get("full_path")
    if isinstance(full, dict) and full.get("gates") is not None:
        full["gates"] = numerical_gates(
            full, thresholds, require_point=False, require_inference=False
        )
    for name, block in (report.get("phases") or {}).items():
        if not isinstance(block, dict) or block.get("gates") is None:
            continue
        gate = evaluation["phase_gates"][name]
        if gate.get("model") == "regime_scorecard":
            # V64 decision layer: structure + regime-relative scorecard + cadence-honest block sign
            # test. No absolute Sharpe, no CI on short windows; concentration reported continuously.
            from .generalization import block_sign_reliability, scorecard_gate
            from .regime_evaluation import phase_scorecard

            period = block.get("period") or calendar[name]
            structural = numerical_gates(
                block, thresholds, require_point=False, require_inference=False
            )
            sign = block_sign_reliability(
                daily, period=period, rule=gate["sign_test"], basket_daily=basket_daily
            )
            card = phase_scorecard(
                store,
                design,
                daily,
                period=period,
                family=sleeve_family,
                net_exposure=abs(float(block.get("maximum_absolute_net_exposure") or 0.0)),
                declared_net_ratio=(
                    abs(float(block["maximum_declared_net_exposure"]))
                    if block.get("maximum_declared_net_exposure") is not None
                    else None
                ),
            )
            block["gates"] = scorecard_gate(
                structural,
                card,
                sign,
                concentration=(
                    block.get("holdout_consistency")
                    if block.get("holdout_consistency") is not None
                    else block.get("development_consistency")
                ),
            )
            continue
        block["gates"] = numerical_gates(
            block,
            thresholds,
            require_inference=gate["require_inference"],
            require_point=gate["minimum_net_sharpe"] is not None,
            minimum_net_sharpe=gate["minimum_net_sharpe"],
        )
    # Folds were gated in _report_run too, also before beta existed, so every fold compared a null
    # beta against the cap and failed. The betas above are inside it; recompute the verdict with
    # the same rule the fold gate uses, or no book can ever have a passing fold and every round
    # ends "failed" with an empty failure list.
    for name, block in (report.get("folds") or {}).items():
        if not isinstance(block, dict) or block.get("gates") is None:
            continue
        block["gates"] = fold_gates(block, thresholds)
    for name, block in (report.get("sealed_folds") or {}).items():
        if not isinstance(block, dict) or block.get("gates") is None:
            continue
        block["gates"] = fold_gates(block, thresholds)
    if isinstance(report.get("sealed_path"), dict) and report["sealed_path"].get("gates") is not None:
        report["sealed_path"]["gates"] = numerical_gates(
            report["sealed_path"], thresholds, require_point=False, require_inference=False
        )
    # V64 sealed-fold law: tier the sealed windows from the sealed basket (store lives here, at
    # the call site) and set the bear/crisis walls on them BEFORE the summary refresh reads them.
    _tier_sealed_verdict(report, run, store, design)

    # R5-B: the positive-fold fraction was counted at report construction from pre-injection
    # (absolute) fold gates. Re-derive it from the sleeve-aware post-beta gates so the summary
    # matches the fold blocks the report displays — sealed windows alone on a wall-crossing
    # verdict (V64 sealed-fold law), visible folds otherwise. Same base/stress cost floors.
    _summary = report.get("generalization") or {}
    _gchecks = _summary.get("checks") or {}
    if "positive_fold_fraction" in _gchecks:
        _blocks = report.get("sealed_folds") or report.get("folds") or {}
        if _blocks:
            _frac = (
                sum(bool((b.get("gates") or {}).get("positive")) for b in _blocks.values())
                / len(_blocks)
            )
            _base = float(thresholds["minimum_positive_fold_fraction"])
            _stress = float(thresholds.get("minimum_positive_fold_fraction_stress", _base))
            _cm = float(getattr(run.simulation, "cost_multiplier", 1.0) or 1.0)
            _mult = _cm / 10_000.0 if _cm > 100.0 else _cm
            _floor = _stress if _mult > 1.0 + 1e-9 else _base
            _gchecks["positive_fold_fraction"] = _frac >= _floor
            _summary["positive_fold_fraction_value"] = round(_frac, 4)

    # The generalization summary is what `numerical_status` reads: it was built inside _report_run
    # from the same pre-beta gates, so it kept reporting "all_fold_risk_activity_costs" and
    # "full_account_safety" as failed on books that pass both. Refreshing the gates without
    # refreshing the summary that summarises them changed nothing the team was told.
    _refresh_post_beta_checks(report, thresholds, full=full)


def _refresh_post_beta_checks(report, thresholds, *, full=None):
    """Recompute the gate-summary checks from the (beta-corrected) persisted block gates.

    V54 FIELD INCIDENT (2026-12-15, inherited by V64): ``crisis_fold_resilience`` was computed inside
    ``_report_run`` from PRE-beta fold gates — every fold failed the null-beta cap there, so
    the gate was False for 36/36 field books even when the post-beta folds pass. The original
    refresh repaired the fold verdicts and two summary checks but not this one.
    """
    generalization = report.get("generalization")
    if not (isinstance(generalization, dict) and isinstance(generalization.get("checks"), dict)):
        return
    checks = generalization["checks"]
    phases = report.get("phases") or {}
    folds = report.get("folds") or {}
    sealed = report.get("sealed_folds") or {}
    # V64 sealed-fold law: on a wall-crossing report the binding fold blocks are the SEALED
    # windows; the static visible folds survive only under advisory "visible:" keys.
    blocks = sealed if sealed else folds
    if "all_fold_risk_activity_costs" in checks:
        checks["all_fold_risk_activity_costs"] = all(
            (block.get("gates") or {}).get("status") == "passed" for block in blocks.values()
        )
    if "full_account_safety" in checks:
        src = report.get("sealed_path") if sealed else full
        checks["full_account_safety"] = (
            (src.get("gates") or {}).get("status") == "passed" if isinstance(src, dict) and src else False
        )
    for name in ("development", "holdout", "catchup"):
        if name in checks and name in phases:
            checks[name] = (phases[name].get("gates") or {}).get("status") == "passed"
    if "crisis_fold_resilience" in checks:
        crisis_ids = (report.get("sealed_tiers") or {}).get("crisis_fold_ids") if sealed else (
            thresholds.get("crisis_fold_ids") or []
        )
        if sealed and crisis_ids is None:
            # no tiering pass happened for this sealed report: fail-closed
            checks["crisis_fold_resilience"] = False
        elif sealed and not crisis_ids:
            pass  # sealed basket held no crash block: the vacuous pass is recorded in tiers
        elif crisis_ids:
            crisis_blocks = [(fid, blocks[fid]) for fid in crisis_ids if fid in blocks]
            if (sealed and len(crisis_blocks) != len(crisis_ids)) or (
                not sealed and not set(crisis_ids) <= set(folds)
            ):
                # Pass-2 F3 mirror: a declared crisis fold absent from the report is a FAILED
                # wall, never a vacated one.
                checks["crisis_fold_resilience"] = False
            else:

                def _fin(v):
                    if isinstance(v, bool) or not isinstance(v, (int, float)):
                        return None
                    f = float(v)
                    return f if f == f and f not in (float("inf"), float("-inf")) else None

                def _ok(b):
                    g = b.get("gates")
                    net = _fin(b.get("net_return"))
                    dd = _fin(b.get("maximum_hourly_drawdown"))
                    return (
                        isinstance(g, dict)
                        and g.get("status") == "passed"
                        and net is not None
                        and net >= -float(thresholds["crisis_fold_maximum_loss"])
                        and dd is not None
                        and dd <= float(thresholds.get("crisis_fold_maximum_drawdown", 0.10))
                    )

                # Pass-2 F3/F4 mirror of _report_run: fail-closed on missing blocks, per-fold
                # AND compounded crisis-set budgets.
                prod = 1.0
                for _, b in crisis_blocks:
                    n = _fin(b.get("net_return"))
                    prod *= 1.0 + (n if n is not None else -1.0)
                checks["crisis_fold_resilience"] = bool(crisis_blocks) and all(
                    _ok(b) for _, b in crisis_blocks
                ) and (prod - 1.0) >= -float(thresholds["crisis_set_maximum_loss"])
    # V64 spine: a demoted check (advisory on never-cross-wall replays) must stay demoted when
    # the summary is recomputed here, or the refresh would resurrect abolished authority.
    _adv = set(generalization.get("advisory_checks") or {})
    generalization["status"] = (
        "passed"
        if checks and all(v is True for k, v in checks.items() if k not in _adv)
        else "failed"
    )


def _sealed_fold_windows(design, wall, end):
    """V64 SEALED-FOLD LAW (organizer order 2026-12-25, V65 planning review): a sealed verdict
    reads sealed dates only.

    The fixed walk-forward folds were always visible-slice windows (in V63: 2022-01..2023-04,
    all before the wall), yet `positive_fold_fraction` / `bear_fold_resilience` were the binding
    reason V63's best book failed its SEALED replay. That was a mislabelled re-test of known
    tape. On a wall-crossing replay the fold checks now run over the sealed region itself:
    each executed sealed phase (start >= training.end) is tiled forward from its own boundary
    with windows of the design's fold length; a trailing partial window counts when it spans at
    least half a fold, otherwise it is dropped (the phase-gate sign tests still cover it).
    """
    evaluation, calendar = design["evaluation"], design["calendar"]
    folds0 = evaluation["folds"]
    if not folds0:
        return []
    first = interval({"start": folds0[0]["start"], "end": folds0[0]["end"]})
    fold_len = first[1] - first[0]
    if fold_len <= pd.Timedelta(0):
        return []
    windows = []
    for phase in ("holdout", "catchup"):
        block = calendar.get(phase)
        if not block:
            continue
        start, stop = interval(block)
        start = max(start, wall)
        stop = min(stop, end)
        k, t = 0, start
        while t < stop:
            u = min(t + fold_len, stop)
            if (u - t) < fold_len / 2:
                break
            windows.append(
                {
                    "id": f"sfold-{phase}-{k + 1}",
                    "phase": phase,
                    "start": t,
                    "end": u,
                    "partial": (u - t) < fold_len,
                }
            )
            t, k = u, k + 1
    return windows


def _tier_sealed_verdict(report, run, store, design):
    """Attach at the store call site: tier the sealed folds from the sealed basket's own path
    (frozen classification thresholds, judged at verdict time), then set the bear and crisis
    walls on those windows. Design-time bear/crisis fold ids belong to the VISIBLE folds and
    decide nothing here. Until this runs, both checks stay False (fail-closed): a report with no
    market pass has no authority to pass a sealed wall."""
    sealed = report.get("sealed_folds")
    if not sealed:
        return
    from . import regimes as regimes_mod
    from .regime_evaluation import basket_daily_equity

    thresholds = design["evaluation"]["thresholds"]
    cls = (design.get("regimes") or {}).get("classification") or {}
    wall = interval(design["calendar"]["training"])[1]
    end = pd.Timestamp(
        ((report.get("sealed_path") or {}).get("period") or {}).get("end")
        or run.simulation.final_state.time
    )
    basket = basket_daily_equity(store)
    seg = basket[(basket.index >= wall) & (basket.index < end)]
    blocks = []
    if cls:
        for w in regimes_mod.classify_regimes(
            seg,
            block_days=int(cls.get("block_weeks", 13)) * 7,
            crash_drawdown=float(cls.get("crash_drawdown", 0.35)),
            crash_return=float(cls.get("crash_return", -0.15)),
            rally_gain=float(cls.get("rally_gain", 0.20)),
        ):
            blocks.append(
                {"start": w.start.isoformat(), "end": w.end.isoformat(), "regime": w.regime}
            )

    def _fin(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        f = float(v)
        return f if f == f and f not in (float("inf"), float("-inf")) else None

    bear_ids, crisis_ids = [], []
    # R5-CF1 (organizer ruling 2026-12-26, option B): crisis tiering is a FOLD-OUTCOME verdict
    # under the design's own frozen crash rule — a fold is crisis when its basket outcome
    # satisfies `return <= crash_return` OR (`drawdown >= crash_drawdown` AND net-down). The
    # previous "overlaps any crash regime block" geometry silently flagged EVERY fold on the
    # corrected tape (crash blocks are dense), turning the crisis set into a demand that a book
    # survive ten consecutive crises — a data-correction artifact, not an editorial choice.
    # The same rule is applied by tools/build_v64_design.py to the visible folds, so sealed and
    # visible verdicts share one definition. Crash thresholds come from the frozen design
    # classification; nothing here is fitted to outcomes.
    crash_return = float(cls.get("crash_return", -0.15))
    crash_drawdown = float(cls.get("crash_drawdown", 0.35))
    for fid, blk in sealed.items():
        p = blk.get("period") or {}
        if not p:
            continue
        s, e = pd.Timestamp(p["start"]), pd.Timestamp(p["end"])
        head = basket[(basket.index >= s) & (basket.index < e)]
        if len(head) < 2:
            continue
        b_ret = float(head.iloc[-1] / head.iloc[0] - 1.0)
        b_dd = float((1 - head / head.cummax()).max())
        if b_ret <= crash_return or (b_dd >= crash_drawdown and b_ret < 0.0):
            crisis_ids.append(fid)
        elif b_ret < 0.0:
            bear_ids.append(fid)
    tiers = {
        "bear_fold_ids": bear_ids,
        "crisis_fold_ids": crisis_ids,
        "basket_blocks": blocks,
        "tier_rule": "fold-outcome-crash-v3",
    }
    report["sealed_tiers"] = tiers
    generalization = report.get("generalization") or {}
    checks = generalization.get("checks") or {}
    if not checks:
        return
    if bear_ids:
        max_dd = float(thresholds.get("maximum_bear_fold_drawdown", 0.10))
        min_sh = float(thresholds.get("minimum_bear_fold_mean_sharpe", 0.0))
        bear_blocks = [sealed[f] for f in bear_ids]
        sharpes = [
            float(b["net_sharpe"]) if _fin(b.get("net_sharpe")) is not None else -99.0
            for b in bear_blocks
        ]
        checks["bear_fold_resilience"] = (
            all(
                _fin(b.get("maximum_hourly_drawdown")) is not None
                and _fin(b["maximum_hourly_drawdown"]) <= max_dd
                for b in bear_blocks
            )
            and (sum(sharpes) / len(sharpes)) >= min_sh
        )
    else:
        checks["bear_fold_resilience"] = True
        tiers["bear_note"] = "no net-negative sealed basket window at verdict time"
    if crisis_ids:
        crisis_dd = float(thresholds.get("crisis_fold_maximum_drawdown", 0.10))
        crisis_loss = float(thresholds["crisis_fold_maximum_loss"])
        crisis_set_loss = float(thresholds["crisis_set_maximum_loss"])
        ok = True
        prod = 1.0
        for fid in crisis_ids:
            b = sealed[fid]
            g = b.get("gates")
            net = _fin(b.get("net_return"))
            dd = _fin(b.get("maximum_hourly_drawdown"))
            ok = ok and (
                isinstance(g, dict)
                and g.get("status") == "passed"
                and net is not None
                and net >= -crisis_loss
                and dd is not None
                and dd <= crisis_dd
            )
            prod *= 1.0 + (net if net is not None else -1.0)
        checks["crisis_fold_resilience"] = ok and (prod - 1.0) >= -crisis_set_loss
    else:
        checks["crisis_fold_resilience"] = True
        tiers["crisis_note"] = "no crash block in the sealed basket at verdict time"
    generalization["verdict_basis"] = "sealed_dates_only"


def _el_damage_window(specification, origin, end):
    """R6 (organizer ruling 2026-12-27, option A): execution_liquidity grades bounded
    DAMAGE INSIDE THE NAMED EPISODE plus its unwind, not the chronic whole-path result of
    the config overlay. The stress replaces engine config for the entire window (costs x3,
    +2h delay), and its drawdown ceiling (0.15) equals the account-governor halt line
    (0.15), so under the corrected tape the clause had silently mutated from a graded
    episode-damage test into a never-touch-the-governor survival duplicate: any halted book
    pins at ~15.0x% and no ceiling value can repair that without voiding the test (numbers
    frozen at 0.15; the chronic path stays bounded by bounded_loss and ruin by
    complete_account). Fail-closed and TOTAL: this resolver never raises — an unusable or
    unparsable episode window yields None, and a missing window FAILS the stress; it never
    vacates it and never aborts a replay. Hour-granular on purpose: the damage is measured
    inline on the hourly equity marks (_episode_drawdown), because the calendar reporter
    period_statistics requires UTC-midnight-aligned day windows and an hour-aligned episode
    must not be silently widened by up to a day on each side.
    """
    params = specification.get("parameters") or {}
    raw_start, raw_end = params.get("start"), params.get("end")
    if not raw_start or not raw_end:
        return None
    try:
        lo = max(origin, utc(raw_start) - pd.Timedelta(hours=24))
        hi = min(end, utc(raw_end) + pd.Timedelta(hours=168))
    except (TypeError, ValueError):
        return None
    if lo >= hi or lo >= end:
        return None
    return lo, hi


def _episode_drawdown(run, lo, hi):
    """Maximum hourly-equity drawdown over (mark_at_or_before_lo, hi]. Total function:
    returns None whenever the slice is unmeasurable (missing marks, non-positive opening,
    non-finite path) so the caller fails the check instead of raising out of a replay.
    """
    marks = run.simulation.hourly_equity
    idx = marks.index
    if idx.empty or idx[0] > lo or idx[-1] < hi:
        return None
    opening_hits = idx[idx <= lo]
    if not len(opening_hits):
        return None
    opening = float(marks.loc[opening_hits[-1]])
    segment = [float(v) for v in marks.loc[(idx > lo) & (idx <= hi)]]
    if not segment or opening <= 0.0:
        return None
    values = [opening] + segment
    if any(v != v or v in (float("inf"), float("-inf")) for v in values):
        return None
    peak = values[0]
    worst = 0.0
    for value in values:
        if value > peak:
            peak = value
        decline = (peak - value) / peak
        if decline > worst:
            worst = decline
    return worst


def _report_run(run, design, origin, end, initial, *, training_only=False):
    evaluation, calendar = design["evaluation"], design["calendar"]

    def measure(period):
        report = period_statistics(
            run,
            period=period,
            origin=origin,
            initial_equity=initial,
            inference=evaluation["inference"],
            field_denominator=design["roster"]["field_denominator"],
        )
        return report

    phases, bridges, previous = {}, {}, None
    for name in ("training", "development", "holdout", "catchup"):
        start, stop = interval(calendar[name])
        start = max(start, origin)
        if start >= end:
            break
        if previous is not None and previous < start:
            bridges["before-" + name] = measure(
                dict(start=previous.isoformat(), end=start.isoformat())
            )
        phases[name] = measure(dict(start=start.isoformat(), end=min(stop, end).isoformat()))
        previous = stop
    folds = {
        fold["id"]: measure({key: fold[key] for key in ("start", "end")})
        for fold in evaluation["folds"]
    }
    for report in folds.values():
        report["gates"] = fold_gates(report, evaluation["thresholds"])
    positive = sum(report["gates"]["positive"] for report in folds.values()) / len(folds)
    checks = {}
    for name, phase_report in phases.items():
        if name == "training":
            continue
        # Every phase needs its own slice: the grouped-mean test runs on the holdout, and the beta
        # is measured on each phase's own window. Assigning `daily` inside the holdout branch only
        # left it unbound for development and catchup, which crashed every assessment with
        # "cannot access local variable 'daily'" after the whole replay had been paid for.
        start, stop = interval(calendar[name])
        daily = run.simulation.daily_returns.loc[
            (run.simulation.daily_returns.index >= start)
            & (run.simulation.daily_returns.index < stop)
        ]
        if name == "holdout":
            phase_report["grouped_mean_inference"] = grouped_mean_t(
                daily.to_numpy(),
                partition=evaluation["holdout_consistency"],
                rule=evaluation["grouped_mean_inference"],
                field_denominator=design["roster"]["field_denominator"],
            )
        # Beta is attached at the call site, where the market store exists, and the gates are
        # recomputed there; this function has no store to measure against.
        gate = evaluation["phase_gates"][name]
        phase_report["gates"] = numerical_gates(
            phase_report,
            evaluation["thresholds"],
            require_inference=gate["require_inference"],
            require_point=gate["minimum_net_sharpe"] is not None,
            minimum_net_sharpe=gate["minimum_net_sharpe"],
        )
        if name == "development" and calendar.get("development") == calendar.get("training"):
            # V64 wall geography: the IS verdict is process-only. The visible-slice
            # performance gate is abolished at the phase level — discipline rides the
            # per-fold gates (cost/activity/risk, crisis and bear resilience, account
            # safety), which are unaffected. The phase report stays recorded organizer-
            # side as evidence; it simply carries no authority.
            phase_report["gate_policy"] = "process_only_visible_slice"
        else:
            checks[name] = phase_report["gates"]["status"] == "passed"
        if name == "holdout":
            consistency = holdout_consistency(
                daily,
                period=calendar[name],
                rule=evaluation["holdout_consistency"],
            )
            phase_report["holdout_consistency"] = consistency
            if gate.get("model") != "regime_scorecard":
                # Under the scorecard model concentration is reported continuously inside the gate
                # detail; the binary 12/12-fail version of this check (V53) selected nothing.
                checks["holdout_concentration"] = consistency["status"] == "passed"
    # V64-B (organizer ruling, pre-freeze): cost-aware positive-fold bar. Base floor binds the
    # base-cost scenario; an explicitly lower stress floor binds doubled-cost scenarios. Cost
    # robustness is retained (2x must still clear the stress floor and every fold gate); only the
    # absolute profitability bar relaxes where doubled costs mechanically eat fold edges.
    _pf_base = float(evaluation["thresholds"]["minimum_positive_fold_fraction"])
    _pf_stress = float(
        evaluation["thresholds"].get("minimum_positive_fold_fraction_stress", _pf_base)
    )
    # run_coupled receives cost_multiplier as a FLOAT scenario multiple (1.0/2.0), but the
    # simulation's cost breakdown stores it in BIPS (multiplier * 10_000). Accept either shape so
    # the doubled-cost scenario is never silently judged against the base-cost floor.
    _cm = float(getattr(run.simulation, "cost_multiplier", 1.0) or 1.0)
    _cost_mult = _cm / 10_000.0 if _cm > 100.0 else _cm
    checks["positive_fold_fraction"] = positive >= (
        _pf_stress if _cost_mult > 1.0 + 1e-9 else _pf_base
    )
    checks["all_fold_risk_activity_costs"] = all(
        report["gates"]["status"] == "passed" for report in folds.values()
    )
    bear_ids = evaluation["thresholds"].get("bear_fold_ids") or []
    # V64 crisis-redesign consistency (organizer ruling B, pre-freeze 2026-12-20): folds inside the
    # designated crisis set are governed by the crisis SURVIVAL wall above (per-fold gates + DD +
    # loss budget + compounded set budget). A mean-Sharpe>=0 profit wall over the exact same
    # collapse folds contradicts that law — it re-demands non-negative risk-adjusted profit from
    # the windows the edition explicitly reclassified to survive, not profit. The bear wall keeps
    # full force on any bear-designated fold NOT covered by the crisis designation.
    _crisis_covered = set(evaluation["thresholds"].get("crisis_fold_ids") or [])
    bear_ids = [fid for fid in bear_ids if fid not in _crisis_covered]
    bear_blocks = [folds[fid] for fid in bear_ids if fid in folds]
    if bear_blocks:
        max_bear_dd = float(evaluation["thresholds"].get("maximum_bear_fold_drawdown", 0.10))
        min_bear_sh = float(evaluation["thresholds"].get("minimum_bear_fold_mean_sharpe", 0.0))
        bear_sharpes = [
            float(b["net_sharpe"]) if b.get("net_sharpe") is not None else -99.0
            for b in bear_blocks
        ]
        checks["bear_fold_resilience"] = (
            all(float(b["maximum_hourly_drawdown"]) <= max_bear_dd for b in bear_blocks)
            and (sum(bear_sharpes) / len(bear_sharpes)) >= min_bear_sh
        )
    # V64: designated crisis folds (episodes where the visible basket itself crashed) are judged at
    # PER-FOLD survival rigor — every one must pass its risk gates, stay inside the crisis drawdown
    # budget, and keep its net loss inside crisis_fold_maximum_loss. V53's 62.5%-fraction and
    # mean-Sharpe>=0 bear gate let defensive scrapers average calm folds over crisis collapses;
    # there is still no averaging escape — but the test of surviving a collapse fold is "did not
    # bleed", not "was profitable". fold-2 (FTX implosion into the Jan rebound) makes per-fold
    # NET-POSITIVE a wall no kit-legal five-parameter book demonstrably clears at 2x costs: the
    # A1 engine replay certified 0/5 witnesses across run9 (blind) and run11 (regime-adaptive),
    # and the same absolute wall was the dominant holdout killer in the previous field anatomy.
    # A frozen wall that no reference book can pass is not rigor, it is a second unmeasurable
    # edition — so the loss budget replaces the positivity demand (pre-freeze, with pins).
    # Profitability still binds everywhere it should: positive_fold_fraction (>= 62.5% of folds),
    # the block sign test, and the bear-fold mean-Sharpe floor all keep an all-negative book out.
    crisis_ids = evaluation["thresholds"].get("crisis_fold_ids") or []
    crisis_blocks = [(fid, folds[fid]) for fid in crisis_ids if fid in folds]
    if crisis_ids:
        # V64 adversarial pass-2 F3: the keys are written UNCONDITIONALLY when the design
        # declares crisis folds. A report whose fold blocks are absent/vacated says FAILED —
        # deleting the evidence never deletes the wall.
        crisis_dd = float(evaluation["thresholds"].get("crisis_fold_maximum_drawdown", 0.10))
        crisis_loss = float(evaluation["thresholds"]["crisis_fold_maximum_loss"])
        crisis_set_loss = float(evaluation["thresholds"]["crisis_set_maximum_loss"])

        def _finite_number(v):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return None
            f = float(v)
            return f if f == f and f not in (float("inf"), float("-inf")) else None

        def _crisis_ok(b):
            g = b.get("gates")
            net = _finite_number(b.get("net_return"))
            dd = _finite_number(b.get("maximum_hourly_drawdown"))
            return (
                isinstance(g, dict)
                and g.get("status") == "passed"
                and net is not None
                and net >= -crisis_loss
                and dd is not None
                and dd <= crisis_dd
            )

        prod = 1.0
        for _, b in crisis_blocks:
            n = _finite_number(b.get("net_return"))
            prod *= 1.0 + (n if n is not None else -1.0)
        checks["crisis_fold_resilience"] = bool(crisis_blocks) and (
            set(crisis_ids) <= set(folds)
        ) and all(_crisis_ok(b) for _, b in crisis_blocks) and (prod - 1.0) >= -crisis_set_loss
    state = run.simulation.final_state
    checks["complete_account_survived"] = not (
        state.halted or state.operational_halt or state.ruined
    )
    checks["carried_account_drawdown"] = (
        state.maximum_drawdown <= evaluation["thresholds"]["maximum_drawdown"]
    )
    full_path = measure(dict(start=origin.isoformat(), end=end.isoformat()))
    full_path["gates"] = numerical_gates(
        full_path, evaluation["thresholds"], require_point=False, require_inference=False
    )
    checks["full_account_safety"] = full_path["gates"]["status"] == "passed"
    # V64 SPINE: under wall geography the visible slice is graded for PROCESS and DISCIPLINE
    # only ("IS rounds are process/discipline gates, not dev-Sharpe ranking"). The two
    # absolute-profit fold checks — positive-fold cadence and the bear-fold mean-Sharpe floor —
    # carry no authority on a replay whose window never crosses the wall. They stay RECORDED
    # (evidence) and are listed in advisory_checks.
    # V64 SEALED-FOLD LAW (organizer order 2026-12-25, after the V65 review found V63's best book
    # was rejected by fold checks that only ever read 2022-01..2023-04 visible tape): on a replay
    # that DOES cross the wall the same five keys stay binding but their VALUES come from sealed
    # windows only — the sealed-region fold tiling below. The static visible-fold verdicts move
    # to advisory_checks under "visible:" keys: recorded evidence, no authority. No threshold
    # changes; the wall itself does not weaken, it relocates onto the dates it claims to test.
    _wall = interval(calendar["training"])[1]
    _advisory: dict[str, bool] = {}
    sealed_folds: dict[str, dict] = {}
    sealed_path: dict | None = None
    sealed_pos = None
    if calendar.get("development") == calendar.get("training") and end <= _wall:
        for _k in ("positive_fold_fraction", "bear_fold_resilience"):
            if _k in checks:
                _advisory[_k] = bool(checks[_k])
    elif calendar.get("development") == calendar.get("training") and end > _wall:
        for _k in (
            "positive_fold_fraction",
            "all_fold_risk_activity_costs",
            "bear_fold_resilience",
            "crisis_fold_resilience",
            "full_account_safety",
        ):
            if _k in checks:
                _advisory["visible:" + _k] = bool(checks.pop(_k))
        for _w in _sealed_fold_windows(design, _wall, end):
            _rep = measure(
                {
                    "start": _w["start"].isoformat().replace("+00:00", "Z"),
                    "end": _w["end"].isoformat().replace("+00:00", "Z"),
                }
            )
            _rep["gates"] = fold_gates(_rep, evaluation["thresholds"])
            _rep["phase"] = _w["phase"]
            _rep["partial_window"] = _w["partial"]
            sealed_folds[_w["id"]] = _rep
        if sealed_folds:
            sealed_pos = (
                sum(bool(r["gates"]["positive"]) for r in sealed_folds.values())
                / len(sealed_folds)
            )
            checks["positive_fold_fraction"] = sealed_pos >= (
                _pf_stress if _cost_mult > 1.0 + 1e-9 else _pf_base
            )
            checks["all_fold_risk_activity_costs"] = all(
                r["gates"]["status"] == "passed" for r in sealed_folds.values()
            )
            # Fail-closed until the store pass tiers these windows (_tier_sealed_verdict);
            # _refresh_post_beta_checks keeps the tiered values after beta.
            checks["bear_fold_resilience"] = False
            checks["crisis_fold_resilience"] = False
            sealed_path = measure(
                {
                    "start": interval(calendar["holdout"])[0]
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "end": end.isoformat().replace("+00:00", "Z"),
                }
            )
            sealed_path["gates"] = numerical_gates(
                sealed_path, evaluation["thresholds"], require_point=False, require_inference=False
            )
            checks["full_account_safety"] = sealed_path["gates"]["status"] == "passed"
        else:
            # A wall-crossing replay with no complete sealed window cannot earn a sealed verdict.
            checks["positive_fold_fraction"] = False
            checks["all_fold_risk_activity_costs"] = False
            checks["bear_fold_resilience"] = False
            checks["crisis_fold_resilience"] = False
            checks["full_account_safety"] = False
    return dict(
        phases=phases,
        bridges=bridges,
        folds=folds,
        sealed_folds=sealed_folds or None,
        sealed_path=sealed_path,
        full_path=full_path,
        account_drawdown=run.simulation.final_state.maximum_drawdown,
        account_halted=state.halted,
        operational_halt=state.operational_halt,
        account_ruined=state.ruined,
        learned_identity=run.learned_identity,
        book_identity=run.stream.sha256(),
        generalization=(
            None
            if training_only
            else dict(
                status=(
                    "passed"
                    if checks and all(
                        v for k, v in checks.items() if k not in _advisory
                    )
                    else "failed"
                ),
                checks=checks,
                advisory_checks=_advisory or None,
                qualifying_fold_fraction=(sealed_pos if sealed_pos is not None else positive),
            )
        ),
        evidence_scope="training_only" if training_only else "full",
        training_checks=dict(checks) if training_only else None,
    )


def verify_report(path, *, binding):
    path = Path(os.path.abspath(path))
    root = _root(path.parent, synthetic=binding.get("classification") == "synthetic")
    _artifact(path, root)
    report = json.loads(path.read_text())
    identity = report.pop("identity")
    if (
        digest(report) != identity
        or report["schema"] != "top40-v64-numerical-v1"
        or report["binding"] != binding
    ):
        raise ValueError("numerical report identity or execution binding changed")
    report["identity"] = identity
    for artifact in report["artifacts"]:
        candidate = root / artifact["path"]
        if candidate.resolve() != candidate or not candidate.is_relative_to(root):
            raise ValueError("numerical artifact escaped its organizer root")
        if _artifact(candidate, root) != artifact:
            raise ValueError("committed numerical artifact changed")
    from .stress_store import verify_stress_store

    for stress in report.get("stresses", {}).values():
        receipt = stress.get("receipt", {})
        if "manifest" in receipt:
            manifest = private_root(
                receipt["manifest"]["path"], synthetic=binding["classification"] == "synthetic"
            )
            if (
                manifest.name != "manifest.json"
                or receipt["manifest"]["sha256"] != receipt["stressed_data"]
            ):
                raise ValueError("cached stress market binding changed")
            verify_stress_store(manifest.parent, expected_id=receipt["stressed_data"])
    return report


def verify_prefix(previous_path, continuation_path, *, previous_binding, continuation_binding):
    """Require exact daily/hourly/fill/funding/event prefixes and every old seam account."""
    previous = verify_report(previous_path, binding=previous_binding)
    continuation = verify_report(continuation_path, binding=continuation_binding)
    if (
        previous_binding != continuation_binding
        or previous["period"]["start"] != continuation["period"]["start"]
    ):
        raise ValueError("continuation source/configuration/data/design/origin changed")
    cutoff = utc(previous["period"]["end"])
    if cutoff >= utc(continuation["period"]["end"]):
        raise ValueError("a continuation must extend the original account")
    for name in previous["scenarios"]:
        old_root, new_root = (
            Path(previous_path).parent / name,
            Path(continuation_path).parent / name,
        )
        for label in (
            "hourly_equity",
            "daily_returns",
            "fills",
            "funding",
            "events",
            "positions",
            "exposures",
            "books",
        ):
            old = read_frame(old_root, label, dtype=str, keep_default_na=False)
            new = read_frame(new_root, label, dtype=str, keep_default_na=False)
            if len(new) < len(old) or not old.equals(new.iloc[: len(old)].reset_index(drop=True)):
                raise ValueError("committed continuous historical prefix changed: " + label)
        old_checkpoints = json.loads((old_root / "checkpoints.json").read_text())
        new_checkpoints = json.loads((new_root / "checkpoints.json").read_text())
        if any(new_checkpoints.get(key) != value for key, value in old_checkpoints.items()):
            raise ValueError("full account checkpoint changed at an earlier phase seam")
    return dict(
        schema="top40-v64-continuation-prefix-v1",
        prefix_verified=True,
        previous=previous["identity"],
        continuation=continuation["identity"],
        previous_exclusive_end=cutoff.isoformat(),
        learned_state_replayed=True,
    )
