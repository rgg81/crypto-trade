"""Predeclared set-diversity checks, separate from economic qualification and copying claims."""

from __future__ import annotations

import dataclasses
import math
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

from .artifacts import digest
from .books import BookStream, load_strategy, run_in_process
from .policy import POLICY, policy_sha256
from .similarity import (
    exposure_cosine,
    holdings_cosine,
    near_duplicate,
    residual_correlation,
    stop_similarity,
)


def reference_returns(store, start, end, *, market=None):
    from .engine import EngineConfig, simulate
    from .references import RefLongTop20
    from .sdk import BookLimits
    from .simulation import load_market

    config = EngineConfig.from_policy()
    market = market or load_market(
        store, start, end, list(store.symbols), prefix_hours=config.participation_lookback_hours
    )
    weeks = list(pd.date_range(start, end - pd.Timedelta(microseconds=1), freq="W-MON", unit="us"))
    stream = run_in_process(
        RefLongTop20(),
        store,
        weeks,
        limits=BookLimits(**dataclasses.asdict(POLICY.limits)),
        run_seed=POLICY.runtime.run_seed,
    )
    return simulate(
        stream.weeks, market, start=start, end=end, cost_multiplier=1.0, config=config
    ).daily_returns


def run_calibration(store, windows):
    """Execute the seeded infrastructure nulls once, entirely before development feedback."""
    from .calibration import fixture_rules, fixture_source
    from .engine import EngineConfig, simulate
    from .sdk import BookLimits
    from .simulation import load_market
    from .verification import implementation_identity

    started = time.time()
    start, end = windows.bounds("training")
    weeks = list(pd.date_range(start, end - pd.Timedelta(microseconds=1), freq="W-MON", unit="us"))
    config = EngineConfig.from_policy()
    market = load_market(
        store, start, end, list(store.symbols), prefix_hours=config.participation_lookback_hours
    )
    limits = BookLimits(**dataclasses.asdict(POLICY.limits))
    streams = []
    hashes = []
    with tempfile.TemporaryDirectory(prefix="top40v9-null-calibration-") as temporary:
        for i, rule in enumerate(
            fixture_rules(POLICY.similarity.null_fixtures, POLICY.similarity.null_seed)
        ):
            source = Path(temporary) / str(i) / "strategy.py"
            source.parent.mkdir()
            source.write_bytes(fixture_source(rule))
            strategy = load_strategy(source)
            stream = run_in_process(
                strategy, store, weeks, limits=limits, run_seed=POLICY.runtime.run_seed
            )
            result = simulate(
                stream.weeks, market, start=start, end=end, cost_multiplier=1.0, config=config
            )
            streams.append((stream, result.daily_returns))
            hashes.append(digest(source.read_text()))
    reference = reference_returns(store, start, end, market=market)
    cosines, correlations = [], []
    for i, (left, returns_left) in enumerate(streams):
        for right, returns_right in streams[i + 1 :]:
            cosine = holdings_cosine(left.weeks, right.weeks)
            correlation = residual_correlation(returns_left, returns_right, reference)
            if cosine is not None:
                cosines.append(cosine)
            if correlation is not None:
                correlations.append(correlation)
    thresholds = calibrated_policy(cosines, correlations)
    return dict(
        schema="top40-v9-diversity-calibration-v1",
        policy=policy_sha256(),
        data=store.id,
        start=start.isoformat(),
        end=end.isoformat(),
        cosines=cosines,
        correlations=correlations,
        thresholds=dataclasses.asdict(thresholds),
        fixture_source_hashes=hashes,
        executed_receipt=dict(
            implementation=implementation_identity(),
            started=started,
            ended=time.time(),
            fixture_count=len(streams),
            exit_code=0,
        ),
        participant_performance_used=False,
    )


def calibrated_policy(cosines, correlations):
    """The inherited frozen calibration procedure, without participant-performance fitting."""
    rules = POLICY.similarity

    def threshold(values, floor):
        values = np.asarray(values, dtype=float)
        if values.ndim != 1 or not len(values) or not np.isfinite(values).all():
            raise ValueError("complete finite null-calibration measurements required")
        value = max(floor, float(np.percentile(values, rules.null_percentile)))
        factor = 10**rules.threshold_decimals
        return math.ceil(value * factor) / factor

    return dataclasses.replace(
        rules,
        cosine_threshold=threshold(cosines, rules.cosine_spec),
        residual_correlation_threshold=threshold(correlations, rules.residual_correlation_spec),
    )


def assess(service, candidates, *, calibration):
    if calibration is None:
        if not service.synthetic:
            raise ValueError("fresh pre-research diversity calibration is required")
        rules = POLICY.similarity
    else:
        if (
            calibration.get("schema") != "top40-v9-diversity-calibration-v1"
            or calibration.get("policy") != policy_sha256()
            or calibration.get("data") != service.store.id
            or calibration.get("end") != service.windows.edges["development"].isoformat()
            or not calibration.get("executed_receipt")
        ):
            raise ValueError("diversity calibration is not bound to the initial training window")
        rules = calibrated_policy(calibration["cosines"], calibration["correlations"])
    loaded = {}
    for team, (frozen, _) in candidates.items():
        root = service.root / "private-results" / frozen["main"]
        loaded[team] = (
            BookStream.from_frame(pd.read_parquet(root / "books_1.0.parquet")),
            pd.read_csv(root / "daily_1.0.csv", index_col=0, parse_dates=True).iloc[:, 0],
            pd.read_parquet(root / "exposures_1.0.parquet"),
        )
    # The fixed public reference is the policy's broad long book, under the same execution contract.
    start, end = service.windows.bounds("development")
    reference = reference_returns(service.store, start, end)
    if len(reference) != 364 or not np.isfinite(reference).all():
        raise ValueError("complete fixed-reference development returns required for diversity")
    pairs = []
    for i, left in enumerate(loaded):
        for right in list(loaded)[i + 1 :]:
            a, b = loaded[left], loaded[right]
            cosine = holdings_cosine(a[0].weeks, b[0].weeks)
            rho = None if reference is None else residual_correlation(a[1], b[1], reference)
            exact = (
                candidates[left][0]["source_sha256"],
                candidates[left][0]["configuration"],
            ) == (candidates[right][0]["source_sha256"], candidates[right][0]["configuration"])
            row = dict(
                a=left,
                b=right,
                cosine=cosine,
                residual_correlation=rho,
                stop_similarity=stop_similarity(a[0].weeks, b[0].weeks),
                realized_exposure_cosine=exposure_cosine(a[2], b[2]),
                exact_clone=exact,
                flagged=exact or near_duplicate(cosine, rho, sim=rules),
            )
            row["identity"] = digest(row)
            pairs.append(row)
    return pairs
