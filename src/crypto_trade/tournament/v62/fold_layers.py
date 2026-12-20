"""V62-A6 transparent fold validation: ALL folds are the validation set; selection is minimax.

V61 ran a P1 "nested" law: the deep-dive ranker scored organizer-sealed folds while team feedback
was fenced to research folds. V62 review addendum F4.2 (confirmed): those folds live INSIDE the
mounted training tape — every bar the sealed layer judges is visible to the strategy at decision
time, the grader is deterministic, and walk-forward legs already score per fold — so the "sealed"
selection is label-level theatre, not blindness. Physical unmount is impossible without breaking
causal continuity (672h lookbacks, drawdown paths), and a hidden subset that teams can replicate
from visible data only breeds selection pressure nobody can audit.

The honest law v2: no hidden folds. Feedback shows every fold leg; the deep-dive ranker scores the
MINIMAX across all predeclared folds (worst-quarter Sharpe at both costs + spread), i.e. exactly
the structure teams can see and must robustly satisfy. The edition still publishes the
minimax-vs-legacy robustness rank correlation so the claim stays falsifiable.

No new calendar days are consumed and no burned window (holdout/catch-up) participates.
"""

from __future__ import annotations

import numpy as np

LAYERS = ("all",)


def layer_ids(design: dict, layer: str = "all") -> list[str]:
    """Fold ids of the (single, transparent) validation layer = every predeclared fold."""
    if layer not in LAYERS:
        raise ValueError(f"unknown fold layer: {layer} (V62-A6 law has only 'all')")
    return [fold["id"] for fold in design["evaluation"]["folds"]]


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


def layer_summary(report: dict, design: dict, *, cost: str = "cost-1.0", layer: str = "all") -> dict:
    """Aggregate one persisted qualification report over the transparent validation layer."""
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
        # V62-A6: minimax = the worst fold is the binding score, not the average of cherry picks.
        worst_fold=(min((r for r in rows if r["net_sharpe"] is not None),
                        key=lambda r: float(r["net_sharpe"]), default={}).get("fold")),
        spread=(round(float(np.max(sharpes) - np.min(sharpes)), 3) if sharpes else None),
        positive_fraction=round(sum(1 for s in sharpes if s > 0) / len(sharpes), 3) if sharpes else None,
        mean_annualized_net=round(float(np.mean(anns)), 4) if anns else None,
        max_drawdown=round(float(np.max(dds)), 4) if dds else None,
        all_gates_passed=bool(rows) and all(r["gates_passed"] for r in rows),
    )
    return summary


def materiality_check(validation_summary: dict, design: dict) -> dict:
    """P5: the (transparent) validation layer must clear the economic-significance bar, not just safety."""
    spec = (design.get("generalization") or {}).get("materiality") or {}
    bar = spec.get("minimum_annual_net_return")
    value = validation_summary.get("mean_annualized_net")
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
