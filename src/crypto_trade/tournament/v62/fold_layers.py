"""P1 nested fold layers: team-visible RESEARCH folds vs organizer-sealed QUALIFICATION folds.

V54 evidence (two editions running): the IS rank computed on folds the teams optimized over via
after-round feedback was ~uncorrelated with unseen-window order. This module implements the fix:
the deep-dive ranker scores the SEALED layer only (feedback never touches it), research folds keep
driving team-facing diagnostics, and the edition must publish the rank-vs-reveal correlation for
both layers so the claim stays falsifiable.

Sealed folds live strictly inside the frozen training calendar; no new calendar days are consumed
and no burned window (holdout/catch-up) participates.
"""

from __future__ import annotations

import numpy as np

LAYERS = ("research", "sealed")


def layer_ids(design: dict, layer: str) -> list[str]:
    """Fold ids belonging to a layer; falls back to all folds when the design predates layering."""
    if layer not in LAYERS:
        raise ValueError(f"unknown fold layer: {layer}")
    folds = design["evaluation"]["folds"]
    if not any("layer" in fold for fold in folds):
        return [fold["id"] for fold in folds] if layer == "research" else []
    return [fold["id"] for fold in folds if fold.get("layer", "research") == layer]


def _annualized(block: dict) -> float | None:
    ret = block.get("net_return")
    period = block.get("period") or {}
    if ret is None or not period.get("start") or not period.get("end"):
        return None
    import pandas as pd

    days = (pd.Timestamp(period["end"]) - pd.Timestamp(period["start"])).days
    if days <= 0:
        return None
    return float(ret) * (365.0 / days)


def layer_summary(report: dict, design: dict, *, cost: str = "cost-1.0", layer: str = "sealed") -> dict:
    """Aggregate one persisted qualification report over a single fold layer."""
    ids = layer_ids(design, layer)
    blocks = ((report.get("scenarios") or {}).get(cost) or {}).get("folds") or {}
    rows = []
    for fid in ids:
        block = blocks.get(fid)
        if block is None:
            continue
        rows.append(
            dict(
                fold=fid,
                net_sharpe=block.get("net_sharpe"),
                annualized_net=_annualized(block),
                max_dd=block.get("maximum_hourly_drawdown"),
                gates_passed=(block.get("gates") or {}).get("status") == "passed",
            )
        )
    sharpes = [float(r["net_sharpe"]) for r in rows if r["net_sharpe"] is not None]
    anns = [float(r["annualized_net"]) for r in rows if r["annualized_net"] is not None]
    dds = [float(r["max_dd"]) for r in rows if r["max_dd"] is not None]
    summary = dict(
        layer=layer,
        cost=cost,
        folds=[r["fold"] for r in rows],
        n=len(rows),
        mean_sharpe=round(float(np.mean(sharpes)), 3) if sharpes else None,
        min_sharpe=round(float(np.min(sharpes)), 3) if sharpes else None,
        positive_fraction=round(sum(1 for s in sharpes if s > 0) / len(sharpes), 3) if sharpes else None,
        mean_annualized_net=round(float(np.mean(anns)), 4) if anns else None,
        max_drawdown=round(float(np.max(dds)), 4) if dds else None,
        all_gates_passed=bool(rows) and all(r["gates_passed"] for r in rows),
    )
    return summary


def materiality_check(sealed_summary: dict, design: dict) -> dict:
    """P5: the sealed layer must clear the declared economic-significance bar, not just safety."""
    spec = (design.get("generalization") or {}).get("materiality") or {}
    bar = spec.get("minimum_annual_net_return")
    value = sealed_summary.get("mean_annualized_net")
    if bar is None or value is None:
        return dict(name="materiality", status="insufficient", bar=bar, value=value)
    return dict(
        name="materiality",
        status="passed" if value >= float(bar) else "failed",
        bar=float(bar),
        value=float(value),
    )


def rank_correlation(a: list[float], b: list[float]) -> float | None:
    """Spearman rho by hand (no scipy in this tree): average-rank ties, Pearson on ranks."""
    if len(a) != len(b) or len(a) < 3:
        return None

    def ranks(xs: list[float]) -> np.ndarray:
        order = np.argsort(np.asarray(xs, dtype=float), kind="stable")
        out = np.empty(len(xs), dtype=float)
        i = 0
        while i < len(order):
            j = i
            xv = xs[order[i]]
            while j + 1 < len(order) and xs[order[j + 1]] == xv:
                j += 1
            out[order[i : j + 1]] = (i + j) / 2.0
            i = j + 1
        return out

    ra, rb = ranks(a), ranks(b)
    if ra.std() <= 1e-15 or rb.std() <= 1e-15:
        return None
    return round(float(np.corrcoef(ra, rb)[0, 1]), 3)
