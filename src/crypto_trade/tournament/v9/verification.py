"""Executed integrity evidence for fitted, account-aware V9 strategies."""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import pandas as pd

from .artifacts import digest
from .coupled import run_coupled
from .invariance import _perturbation_measures
from .policy import POLICY, policy_sha256
from .snapshot import build_is_mount, verify_generation
from .source_review import review
from .store import CausalStore, StoreTransform


def implementation_identity():
    root = Path(__file__).parent
    files = {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*.py"))
    }
    repository = root.parents[3]
    dependencies = [repository / "uv.lock", repository / "pyproject.toml"]
    dependencies += sorted((repository / "scripts").glob("top40v9_*"))
    dependencies += sorted((repository / "tournament/top40-v9/prompts").glob("*.md"))
    dependencies += sorted((repository / "tournament/top40-v9/schemas").glob("*.json"))
    for path in dependencies:
        files[str(path.relative_to(repository))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest(files)


def books_equal(a, b, *, tolerance=1e-9):
    if len(a.weeks) != len(b.weeks):
        return False
    for left, right in zip(a.weeks, b.weeks, strict=True):
        if (
            left.status != "valid"
            or right.status != "valid"
            or left.decision_time != right.decision_time
        ):
            return False
        first = {p.symbol: (p.weight, p.stop) for p in left.book.positions}
        second = {p.symbol: (p.weight, p.stop) for p in right.book.positions}
        if first.keys() != second.keys() or any(
            not np.allclose(first[s], second[s], rtol=0, atol=tolerance) for s in first
        ):
            return False
    return True


def verify_strategy(
    source,
    store,
    *,
    worker,
    start,
    end,
    training_start,
    warmup_start,
    scratch,
    runtime_identity,
    require_confinement=True,
    base=None,
    cost_multiplier=1.0,
    horizon_days=None,
    policy=POLICY,
    config=None,
    refit_weeks=None,
    prefix_store=None,
):
    """One bounded suite, cacheable only for the complete verified identity.

    Every transform reaches both fitting and decisions. The underlying execution account stays
    on the same market; its causal view is consistently renamed, shifted and rescaled.
    """
    original_implementation = implementation_identity()
    scratch = Path(scratch)
    scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
    verify_generation(store.root, expected_id=store.id)
    source_sha = hashlib.sha256(Path(source).read_bytes()).hexdigest()
    exposed = store.exposed_symbols(pd.Timestamp(start) - pd.Timedelta(hours=1))
    options = dict(sdk_package=worker.sdk_package) if worker.sdk_package != "t9sdk" else {}
    source_ok = not review(Path(source).read_text(), asset_names=frozenset(exposed), **options)
    cut = pd.Timestamp(start) + (pd.Timestamp(end) - pd.Timestamp(start)) / 2
    cut = cut.normalize() - pd.Timedelta(days=cut.weekday())
    if cut <= pd.Timestamp(start):
        raise ValueError("integrity window must contain at least two weeks")
    if prefix_store is not None:
        if (
            not isinstance(prefix_store, CausalStore)
            or prefix_store.transform is not None
            or prefix_store.kind != "mount"
            or prefix_store.manifest.get("parent") != store.id
            or prefix_store.start != store.start
            or prefix_store.cut != cut
            or prefix_store.end != cut
        ):
            raise ValueError(
                "integrity prefix must be the exact original data clipped at its fixed cutoff"
            )
        prefix_store = CausalStore.open(
            prefix_store.root, expected_id=prefix_store.id, kind="mount"
        )
    reports = []

    def confined(report):
        reports.append(report)
        if require_confinement and (
            worker.sandbox != "bwrap"
            or type(report.get("landlock")) is not int
            or report["landlock"] < 1
        ):
            raise ValueError("actual OS and Landlock confinement evidence is required")

    args = dict(
        worker=worker,
        start=start,
        end=end,
        training_start=training_start,
        warmup_start=warmup_start,
        cost_multiplier=cost_multiplier,
        on_up=confined,
        horizon_days=horizon_days
        if horizon_days is not None
        else (worker.configuration or {}).get("training", {}).get("horizon_days", 7),
        refit_weeks=refit_weeks
        if refit_weeks is not None
        else (worker.configuration or {}).get("training", {}).get("refit_weeks", 13),
        failure_root=scratch / "unobserved-failures",
        policy=policy,
        config=config,
    )
    first = base or run_coupled(source, store, **args)
    repeat = run_coupled(source, store, **args)
    checks = {
        "source": source_ok,
        "determinism": books_equal(first.stream, repeat.stream)
        and first.simulation.final_state.to_json() == repeat.simulation.final_state.to_json(),
    }
    rename = {
        name: "asset" + hashlib.sha256(name.encode()).hexdigest()[:16] for name in store.names
    }
    rules = policy.invariance
    transforms = {
        "calendar_" + str(days): StoreTransform(shift=pd.Timedelta(days=days))
        for days in (*rules.calendar_shift_days, rules.full_shift_days)
    }
    transforms.update(
        symbols=StoreTransform(rename=rename),
        units=StoreTransform(
            price_scale=rules.magnitude_factor, volume_scale=1 / rules.magnitude_factor
        ),
        perturbation=StoreTransform(
            perturb_sigma=rules.perturb_sigma, perturb_seed=rules.perturb_seed
        ),
    )
    for name, transform in transforms.items():
        transformed = run_coupled(source, store, transform=transform, **args)
        if name == "perturbation":
            same, weight, stop = _perturbation_measures(
                first.stream.weeks, transformed.stream.weeks
            )
            if all(not week.book.positions for week in first.stream.weeks) and books_equal(
                first.stream, transformed.stream
            ):
                stop = 0.0  # Two valid cash paths have no stop distances to compare.
            checks[name] = (
                same / len(first.stream.weeks) >= rules.perturb_min_same_symbols
                and weight <= rules.perturb_max_mean_abs_weight
                and stop <= rules.perturb_max_mean_abs_stop
            )
        else:
            checks[name] = books_equal(
                first.stream, transformed.stream, tolerance=policy.invariance.book_tolerance
            )
    prefix_args = args | dict(end=cut)
    original_prefix = run_coupled(source, store, **prefix_args)
    corrupted = run_coupled(
        source,
        store,
        transform=StoreTransform(corrupt_after=cut, corrupt_seed=rules.corrupt_seed),
        **prefix_args,
    )
    checks["future_corruption"] = books_equal(original_prefix.stream, corrupted.stream)
    if prefix_store is None:
        mount_id = build_is_mount(store.root, scratch / "prefix-mounts", cut=cut)
        clipped = CausalStore.open(scratch / "prefix-mounts" / ("is-" + mount_id))
    else:
        clipped = prefix_store
    prefix = run_coupled(source, clipped, **prefix_args)
    checks["append_invariance"] = books_equal(original_prefix.stream, prefix.stream)
    checks["implementation_unchanged"] = implementation_identity() == original_implementation
    return dict(
        schema=f"{policy.edition}-coupled-integrity-v1",
        passed=all(checks.values()),
        checks=checks,
        source=source_sha,
        configuration=worker.configuration or {},
        data=store.id,
        start=str(start),
        end=str(end),
        runtime=runtime_identity,
        policy=policy_sha256(policy),
        implementation=original_implementation,
        cost_multiplier=cost_multiplier,
        confinement_observed=bool(reports) and all(type(r.get("landlock")) is int for r in reports),
        readiness_evidence=require_confinement,
    )
