"""Outer selection gates on one continuous path; never a claim of fresh final evidence."""

from __future__ import annotations

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.metrics import cagr
from crypto_trade.tournament.v9.qualification import qualify
from crypto_trade.tournament.v9.statistics import stationary_mean_lower_bound

from .policy import ENGINE_POLICY


def daily_evidence(values, start, end):
    expected = pd.date_range(start, end, inclusive="left", freq="D", unit="us")
    if not isinstance(values, pd.Series) or not values.index.equals(expected):
        raise ValueError("complete ordered UTC daily evidence is required")
    data = values.to_numpy(dtype=float)
    if not np.isfinite(data).all() or (data <= -1).any():
        raise ValueError("daily evidence must be finite and non-ruined")
    return data


def qualify_outer(
    plan,
    policy,
    *,
    team,
    source_sha256,
    scenarios,
    daily,
    candidates,
    integrity_ok,
    provenance_ok,
    bootstrap_sample_ceiling=20_000,
):
    """The candidate count is the whole frozen outer batch, including later failures.

    Threshold calibration, source freeze and producer authenticity are checked by the service.
    These statistical diagnostics alone cannot authenticate a supplied return series.
    """
    if (
        type(candidates) is not int
        or not 1 <= candidates <= len(ENGINE_POLICY.teams) * plan.research_rounds
    ):
        raise ValueError("the original frozen outer candidate count is required")
    if set(scenarios) != {1.0, 2.0} or set(daily) != {1.0, 2.0}:
        raise ValueError("both independent cost scenario paths are required")
    start, end = plan.outer[0].bounds[0], plan.outer[-1].bounds[1]
    if any((b.bounds[1] - b.bounds[0]).days < policy.minimum_block_days for b in plan.outer):
        raise ValueError("insufficient chronological block evidence")
    if policy.minimum_block_days < max(7, plan.outcome_horizon_days):
        raise ValueError("outer blocks cannot be shorter than the declared outcome horizon")
    if (end - start).days < policy.bootstrap_block_days * 2:
        raise ValueError("insufficient history for the specified dependence blocks")
    economic = qualify(
        team,
        source_sha256,
        scenarios[1.0],
        scenarios[2.0],
        stage="development",
        integrity_ok=integrity_ok,
        provenance_ok=provenance_ok,
    )
    failures = list(economic.failures)
    diagnostics = {}
    for cost in (1.0, 2.0):
        values = daily_evidence(daily[cost], start, end)
        growth = float(np.expm1(np.log1p(values).sum()))
        if (
            not np.isfinite(growth)
            or not np.isclose(growth, scenarios[cost].growth, atol=1e-10)
            or not np.isclose(cagr(daily[cost]), scenarios[cost].cagr, rtol=1e-9, atol=1e-12)
        ):
            raise ValueError("scenario economics disagree with the continuous daily path")
        blocks = [
            float(
                np.expm1(
                    np.log1p(
                        daily[cost]
                        .loc[
                            (daily[cost].index >= block.bounds[0])
                            & (daily[cost].index < block.bounds[1])
                        ]
                        .to_numpy(dtype=float)
                    ).sum()
                )
            )
            for block in plan.outer
        ]
        best = int(np.argmax(blocks))
        leave_best = float(
            np.expm1(sum(np.log1p(value) for i, value in enumerate(blocks) if i != best))
        )
        lower = stationary_mean_lower_bound(
            values,
            alpha=ENGINE_POLICY.evidence.field_error / candidates,
            samples=policy.bootstrap_samples,
            expected_block=policy.bootstrap_block_days,
            seed=policy.bootstrap_seed,
            sample_ceiling=bootstrap_sample_ceiling,
        )
        name = f"{cost:g}x"
        for bad, reason in (
            (min(blocks) < -policy.maximum_block_loss, "worst_block_loss"),
            (leave_best <= policy.minimum_leave_best_growth, "leave_best_block_out"),
            (lower <= 0, "nonpositive_confidence_lower_bound"),
        ):
            if bad:
                failures.append(name + ":" + reason)
        diagnostics[name] = dict(
            growth=growth,
            block_growth=blocks,
            worst_block_growth=min(blocks),
            best_block=best,
            leave_best_block_out_growth=leave_best,
            confidence_lower=lower,
        )
    return dict(
        schema="top40-v10-outer-qualification-v1",
        team=team,
        source_sha256=source_sha256,
        status="outer_selection_pass" if not failures else "ineligible",
        failures=failures,
        score=economic.score,
        diagnostics=diagnostics,
        candidates=candidates,
        alpha=ENGINE_POLICY.evidence.field_error / candidates,
        plan=plan.identity,
        outer_policy=policy.identity,
        final_evidence=False,
    )
