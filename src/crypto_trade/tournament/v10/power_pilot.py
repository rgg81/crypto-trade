"""Training-only operating-characteristic pilot; never qualification or a strategy backtest."""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.acquire.archives import (
    ArchiveKey,
    ArchiveStore,
    _parse_checksum,
    read_kline_zip,
)
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.statistics import (
    stationary_bootstrap_indices,
    stationary_mean_lower_bound,
)

from .acquire import ResearchScope
from .paths import private_root
from .plan import Interval, utc
from .policy import ENGINE_POLICY, OuterPolicy, require_runtime
from .release import artifact


def wilson(successes, total):
    z = 1.959963984540054
    p, denominator = successes / total, 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    radius = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return [max(0.0, centre - radius), min(1.0, centre + radius)]


def study(
    returns,
    policy,
    *,
    days,
    candidates=8,
    experiments=100,
    seed=20261030,
    bootstrap_sample_ceiling=20_000,
):
    if (
        type(days) is not int
        or days < 364
        or days % 91
        or type(candidates) is not int
        or not 1 <= candidates <= 8
        or type(experiments) is not int
        or not 5 <= experiments <= 1000
        or type(seed) is not int
        or seed < 0
        or policy.minimum_block_days > 91
    ):
        raise ValueError("bounded preregistered pilot dimensions required")
    values = np.asarray(returns, dtype=float)
    if (
        values.ndim != 1
        or len(values) < days
        or not np.isfinite(values).all()
        or (values <= -1).any()
        or np.std(values, ddof=1) <= 0
    ):
        raise ValueError("complete nonconstant training returns are required")
    # Fixed 10% annual noise and injected net arithmetic drift are controlled experiments.
    residuals = (values - values.mean()) * (0.1 / math.sqrt(365) / np.std(values, ddof=1))
    indices = stationary_bootstrap_indices(
        len(values),
        samples=max(100, experiments * candidates),
        expected_block=policy.bootstrap_block_days,
        seed=seed,
    )[: experiments * candidates, :days]
    paths = residuals[indices]
    alpha = ENGINE_POLICY.evidence.field_error / candidates
    lower = np.array(
        [
            stationary_mean_lower_bound(
                path,
                alpha=alpha,
                samples=policy.bootstrap_samples,
                expected_block=policy.bootstrap_block_days,
                seed=policy.bootstrap_seed,
                sample_ceiling=bootstrap_sample_ceiling,
            )
            for path in paths
        ]
    )
    rows = []
    for annual_mean in (0.0, 0.05, 0.10, 0.20, 0.40):
        delta = annual_mean / 365
        samples = paths + delta
        if (samples <= -1).any():
            raise ValueError("controlled pilot generated a ruined return")
        block_logs = np.log1p(samples).reshape(-1, days // 91, 91).sum(axis=2)
        worst = np.expm1(block_logs.min(axis=1))
        leave_best = np.expm1(block_logs.sum(axis=1) - block_logs.max(axis=1))
        # The exact fixed-seed percentile bound translates by a constant mean shift.
        passed = (
            (lower + delta > 0)
            & (worst >= -policy.maximum_block_loss)
            & (leave_best > policy.minimum_leave_best_growth)
        )
        field = passed.reshape(experiments, candidates).any(axis=1)
        rows.append(
            dict(
                injected_annual_arithmetic_mean=annual_mean,
                candidate_pass_rate=float(passed.mean()),
                field_any_pass_rate=float(field.mean()),
                field_monte_carlo_interval_95=wilson(int(field.sum()), experiments),
            )
        )
    return dict(
        days=days,
        candidates=candidates,
        experiments=experiments,
        annual_noise_volatility=0.1,
        alpha=alpha,
        rows=rows,
    )


def benchmark_returns(root, training, *, synthetic=False):
    root = private_root(root, synthetic=synthetic)
    store, frames, inputs = ArchiveStore(root / "archives"), [], []
    start, end = training.bounds
    for month in pd.period_range(
        start.strftime("%Y-%m"), (end - pd.Timedelta(hours=1)).strftime("%Y-%m"), freq="M"
    ):
        key = ArchiveKey("klines_1h_monthly", "BTCUSDT", str(month))
        record = store.record(key)
        if record is None or record["status"] != "ok":
            raise ValueError("pilot requires every verified training benchmark archive")
        path = private_root(store.path(key), synthetic=synthetic)
        entry = dict(path=str(path), sha256=record["sha256"])
        artifact(entry, synthetic=synthetic)
        sidecar = private_root(store.checksum_path(key), synthetic=synthetic)
        if (
            not sidecar.is_file()
            or sidecar.is_symlink()
            or sidecar.stat().st_nlink != 1
            or sidecar.stat().st_size > 4096
        ):
            raise ValueError("bounded regular source checksum required")
        if _parse_checksum(sidecar.read_text(), key.filename) != record["sha256"]:
            raise ValueError("training benchmark checksum changed")
        frame = read_kline_zip(path, "BTCUSDT", source="verified_monthly")
        frames.append(frame.loc[(frame.open_time >= start) & (frame.open_time < end)])
        inputs.append(entry)
    bars = pd.concat(frames).sort_values("open_time")
    expected = pd.date_range(start, end, inclusive="left", freq="h")
    if not pd.DatetimeIndex(bars.open_time).equals(expected):
        raise ValueError("training benchmark must contain every hour exactly once")
    closes = bars.set_index("open_time")["close"].resample("D").last()
    before = closes.shift(1)
    before.iloc[0] = bars.iloc[0]["open"]
    result = closes / before - 1
    if not np.isfinite(result).all():
        raise ValueError("training benchmark contains invalid daily returns")
    return result, inputs


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True, type=Path)
    parser.add_argument("--proposal", required=True, type=Path)
    parser.add_argument("--raw", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    require_runtime()
    scope = ResearchScope(**json.loads(args.scope.read_text()))
    proposal = json.loads(args.proposal.read_text())
    training = Interval(**proposal["training"])
    if (
        proposal.get("research_scope") != scope.identity
        or training.bounds[0] < utc(scope.start)
        or training.bounds[1] > utc(scope.end)
    ):
        raise ValueError("pilot training interval exceeds authorized exposed history")
    out = private_root(args.out)
    policy = OuterPolicy(91, 0.1, 0.0)
    design = dict(
        schema="top40-v10-training-power-pilot-design-v1",
        scope=scope.identity,
        training=dataclasses.asdict(training),
        policy=dataclasses.asdict(policy),
        days=[364, 728],
        candidates=8,
        experiments=100,
        seed=20261030,
        benchmark="BTCUSDT",
        drift="net annual arithmetic mean",
        means=[0.0, 0.05, 0.10, 0.20, 0.40],
        annual_noise_volatility=0.1,
        classification="organizer_statistical_pilot",
        readiness_evidence=False,
    )
    if out.exists():
        raise ValueError("a pilot design/result is never silently overwritten")
    out.mkdir(parents=True, mode=0o700)
    atomic_json(out / "design.json", design)  # Freeze before opening any benchmark returns.
    values, inputs = benchmark_returns(args.raw, training)
    values.to_csv(out / "training-benchmark.csv")
    rows = []
    for days in design["days"]:
        print(f"pilot: {days} days, 100 independent simulated fields", flush=True)
        rows.append(study(values, policy, days=days))
    report = dict(
        schema="top40-v10-training-power-pilot-v1",
        design=digest(design),
        inputs=inputs,
        results=rows,
        evaluation_returns_used=False,
        readiness_evidence=False,
        production_thresholds_frozen=False,
        limits=[
            "Single benchmark residual generator; no trading strategy or market model.",
            "One synthetic net-cost return path, not independent 1x/2x engine accounts.",
            "Economic, hourly risk, source, provenance and final gates are excluded.",
            "Monte Carlo intervals condition on this empirical generator.",
            "A complete-generation calibration is still required before launch.",
        ],
    )
    atomic_json(out / "report.json", report)
    print(json.dumps(report["results"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
