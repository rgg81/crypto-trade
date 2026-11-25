"""Freeze training-only statistical diagnostics before any sealed performance opens."""

from __future__ import annotations

import dataclasses
import json
import signal

import numpy as np

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v9.statistics import stationary_mean_lower_bound
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v10.power_pilot import study

from .benchmarks import btc_returns
from .paths import exclusive, private_root
from .policy import require_runtime
from .release import artifact
from .service import file_entry


def calibrate(generation, root, *, plan, policy, synthetic=False):
    require_runtime()
    generation = private_root(generation, synthetic=synthetic)
    root = private_root(root, synthetic=synthetic)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive(root / ".lock", synthetic=synthetic):
        design = dict(
            schema="top40-v12-calibration-design-v1",
            data=plan.data_sha256,
            training=dataclasses.asdict(plan.training),
            policy=dataclasses.asdict(policy),
            days=364,
            candidates=8,
            experiments=25,
            seed=20261103,
            maximum_seconds=1800,
            tail_draw_counts=[25_000, 50_000, 100_000],
            tail_seeds=[20261103, 20261104, 20261105],
            evaluation_returns_used=False,
            method="Fixed training-residual null/power diagnostic; no threshold optimization",
        )
        design_id = digest(design)
        target = root / "calibration.json"
        if target.exists():
            held = json.loads(target.read_text())
            if held.get("design") != design_id:
                raise ValueError("calibration inputs changed; the existing evidence is immutable")
            for entry in held["experiment_artifacts"]:
                artifact(entry, synthetic=synthetic)
            return held
        if (root / "design.json").exists():
            raise ValueError("an unfinished calibration needs explicit reconciliation")
        atomic_json(root / "design.json", design)
        mount_id = build_is_mount(generation, root / "training", cut=plan.training.bounds[1])
        store = CausalStore.open(root / "training" / ("is-" + mount_id))
        if store.manifest["parent"] != plan.data_sha256 or store.end != plan.training.bounds[1]:
            raise ValueError("calibration may read only the bound training partition")
        values = btc_returns(store, plan.training.bounds[0], plan.training.bounds[1])
        if len(values) < 364:
            raise ValueError("insufficient training history for the 52-week holdout diagnostic")
        values.to_csv(root / "training-benchmark.csv")

        def deadline(signum, frame):
            raise TimeoutError("bounded calibration expired; original design and inputs retained")

        previous = signal.signal(signal.SIGALRM, deadline)
        signal.alarm(design["maximum_seconds"])
        try:
            result = study(
                values,
                policy,
                days=364,
                candidates=8,
                experiments=25,
                seed=20261103,
                bootstrap_sample_ceiling=100_000,
            )
            residual = values.to_numpy()[-364:]
            residual = residual - residual.mean()
            tails = []
            for draws in design["tail_draw_counts"]:
                bounds = [
                    stationary_mean_lower_bound(
                        residual,
                        alpha=0.01 / 8,
                        samples=draws,
                        expected_block=policy.bootstrap_block_days,
                        seed=seed,
                        sample_ceiling=100_000,
                    )
                    for seed in design["tail_seeds"]
                ]
                tails.append(
                    dict(
                        draws=draws,
                        alpha=0.01 / 8,
                        expected_tail_draws=draws * 0.01 / 8,
                        lower_bounds=bounds,
                        seed_spread=float(np.ptp(bounds)),
                    )
                )
            result["tail_stability"] = tails
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
        atomic_json(root / "experiment.json", result)
        receipt = dict(
            schema="top40-v12-training-calibration-v1",
            synthetic=synthetic,
            design=design_id,
            data=plan.data_sha256,
            training=dataclasses.asdict(plan.training),
            outer_policy=policy.identity,
            evaluation_returns_used=False,
            method=design["method"],
            readiness_evidence=False,
            experiment_artifacts=[
                file_entry(root / name)
                for name in ("design.json", "training-benchmark.csv", "experiment.json")
            ],
            limits=[
                "Conditional diagnostic on one training residual generator.",
                "Monte Carlo uncertainty is reported; this does not certify a false-positive rate.",
                "Trading, funding and execution gates still require separate qualification.",
            ],
        )
        atomic_json(target, receipt)
        return receipt
