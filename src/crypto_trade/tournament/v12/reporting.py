"""Explicit-period reports; historical and forward observations never share a return series."""

from __future__ import annotations

import numpy as np
import pandas as pd

from .plan import utc

EVIDENCE = (
    "research",
    "retrospective_out_of_sample",
    "forward_paper",
    "organizer_training_reference",
)


def paper_returns(hourly, *, start, end, initial_equity):
    """Include the actual partial day without changing the engine's completed-day convention."""
    start, end = utc(start), utc(end)
    expected = pd.date_range(start + pd.Timedelta(hours=1), end, freq="h", unit="us")
    if (
        end <= start
        or not hourly.index.equals(expected)
        or not np.isfinite(hourly).all()
        or (hourly <= 0).any()
        or not np.isfinite(initial_equity)
        or initial_equity <= 0
    ):
        raise ValueError("paper reporting needs a complete positive hourly equity path")
    boundaries = [start, *pd.date_range(start.normalize() + pd.Timedelta(days=1), end, freq="D")]
    if boundaries[-1] != end:
        boundaries.append(end)
    equity = np.r_[initial_equity, hourly.reindex(boundaries[1:]).to_numpy()]
    return pd.Series(
        equity[1:] / equity[:-1] - 1,
        index=pd.DatetimeIndex([stamp.normalize() for stamp in boundaries[:-1]]),
        dtype=float,
    )


def performance(daily, *, start, end, cost, evidence_class, exposures=None, btc=None):
    start, end = utc(start), utc(end)
    if end <= start or evidence_class not in EVIDENCE or cost not in (1.0, 2.0):
        raise ValueError("an actual period, evidence class and cost scenario are required")
    expected = pd.date_range(start.normalize(), end.ceil("D"), freq="D", inclusive="left")
    values = daily.loc[(daily.index >= start.normalize()) & (daily.index < end)]
    if not values.index.equals(expected) or not np.isfinite(values).all() or (values <= -1).any():
        raise ValueError("performance needs the complete ordered daily path for its actual period")
    weekly = []
    for week, group in values.resample("W-MON", closed="left", label="left"):
        a, b = max(start, week), min(end, week + pd.Timedelta(weeks=1))
        weekly.append(
            dict(
                start=a.isoformat(),
                end=b.isoformat(),
                end_exclusive=True,
                return_fraction=float(np.expm1(np.log1p(group).sum())),
                partial_week=a != week or b != week + pd.Timedelta(weeks=1),
                cost_scenario=cost,
                evidence_class=evidence_class,
            )
        )
    result = dict(
        period=dict(
            start=start.isoformat(), end=end.isoformat(), end_exclusive=True, timezone="UTC"
        ),
        cost_scenario=cost,
        evidence_class=evidence_class,
        return_fraction=float(np.expm1(np.log1p(values).sum())),
        weekly=weekly,
    )
    if exposures is not None:
        frame = exposures.loc[(exposures.time > start) & (exposures.time <= end)]
        grouped = frame.groupby("time").weight
        hours = pd.date_range(start + pd.Timedelta(hours=1), end, freq="h")
        result["exposure"] = dict(
            average_gross=float(
                grouped.apply(lambda x: x.abs().sum()).reindex(hours, fill_value=0).mean()
            )
            if len(frame)
            else 0.0,
            average_net=float(grouped.sum().reindex(hours, fill_value=0).mean())
            if len(frame)
            else 0.0,
            symbols=sorted(frame.symbol.unique().tolist()),
        )
    if btc is not None:
        benchmark = btc.reindex(values.index)
        if not np.isfinite(benchmark).all():
            raise ValueError("BTC benchmark coverage differs from the report period")
        variance = float(benchmark.var(ddof=1))
        result["beta_to_btc"] = None if variance <= 0 else float(values.cov(benchmark) / variance)
        result["btc_price_return"] = float(np.expm1(np.log1p(benchmark).sum()))
        result["btc_basis"] = "unlevered price return, before trading fees and funding"
    result["cash_return"] = 0.0
    return result


def joint_losses(series):
    frame = pd.DataFrame(series)
    if frame.empty or frame.isna().any().any() or not np.isfinite(frame.to_numpy()).all():
        raise ValueError("joint diagnostics require aligned complete daily paths")
    return dict(
        return_correlation=frame.corr().astype(object).where(lambda x: x.notna(), None).to_dict(),
        all_negative_days=int((frame < 0).all(axis=1).sum()),
        worst_equal_weight_day=float(frame.mean(axis=1).min()),
    )


def field_report(results, *, plan, phase, synthetic=False):
    from .release import artifact

    window = plan.holdout if phase == "holdout" else plan.catchup
    start, end = window.bounds
    costs = {}
    for cost in ("1.0", "2.0"):
        paths = {}
        for row in results:
            entry = row.get("paths", {}).get(cost, {}).get("daily")
            if entry is None:
                continue
            path = artifact(entry, synthetic=synthetic)
            series = pd.read_csv(path, index_col=0).iloc[:, 0]
            series.index = pd.to_datetime(series.index, utc=True)
            paths[row["team"]] = series.loc[(series.index >= start) & (series.index < end)]
        costs[cost] = dict(
            evaluated_teams=sorted(paths),
            joint_losses=joint_losses(paths) if paths else None,
        )
    source_groups = {}
    for row in results:
        if row.get("source_sha256"):
            source_groups.setdefault(row["source_sha256"], []).append(row["team"])
    return dict(
        schema="top40-v12-field-report-v1",
        phase=phase,
        period=dict(
            start=start.isoformat(), end=end.isoformat(), end_exclusive=True, timezone="UTC"
        ),
        evidence_class="retrospective_out_of_sample",
        cross_edition_independent=False,
        confidence_denominator=8,
        costs=costs,
        duplicate_source_warnings=[teams for teams in source_groups.values() if len(teams) > 1],
        outcomes=[
            dict(team=row["team"], status=row["status"], failures=row.get("failures", []))
            for row in results
        ],
        paper_selection="user_decides",
        minimum_paper_weeks=13,
    )
