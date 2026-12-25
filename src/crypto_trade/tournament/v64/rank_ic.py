"""V64-B2: rank-IC signal diagnostics.

V61 feedback reported only conformance (gates, Sharpe, DD, beta). Teams iterated toward "safe on
the scoreboard" instead of "informative about the cross-section": the post-mortem showed dev->holdout
Sharpe correlation 0.33 — the field was selecting books that fit the tape, not books that knew
something. The rank information coefficient of the book's OWN decisions — how well next-period
cross-sectional returns agree with this week's weight ranking — is the cheapest honest signal-quality
measure computable purely from the engine's recorded weekly positions.

This is a diagnostic, not a gate (V58 law: no unsatisfiable walls). It is shown back to a team only
for its own lane: it compares that lane's recorded weights against realized returns on the shared
tape the team already sees through its own measured book.

Causal note: forward returns are future relative to each entry week on purpose — this measures the
quality of decisions that were made on information available at the entry. The diagnostic itself is
computed after the measurement window closes and is never fed back during a sealed window.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def weekly_rank_ic(run, store, *, horizon_days: int = 7, minimum_names: int = 4) -> dict | None:
    """Per-entry-week Spearman IC of weight_at_entry vs the following ``horizon_days`` returns.

    Returns ``None`` when the lane is too thin to say anything (no positions, or fewer than
    ``minimum_names`` tradeable names in every week). Otherwise a summary dict:
    ``weeks`` (usable entry weeks), ``mean``, ``median``, ``positive_fraction``, ``t_stat``
    (mean / standard error; None when degenerate) and ``worst_week``/``best_week``.
    """
    positions = getattr(run.simulation, "weekly_positions", None)
    if positions is None or len(positions) == 0:
        return None
    hours = store.hours
    close = np.asarray(store.raw_array("bars/close"), dtype=np.float64)
    traded = np.asarray(store.raw_array("traded"), dtype=np.bool_)
    frame = pd.DataFrame(
        np.where(traded, close, np.nan), index=hours[: len(close)], columns=list(store.symbols)
    )
    log_close = np.log(frame.resample("1D").last())
    forward = log_close.shift(-int(horizon_days)) - log_close
    ics: list[tuple[str, float]] = []
    for week, group in positions.groupby("week", sort=True):
        weights = pd.to_numeric(
            group.set_index("symbol")["weight_at_entry"], errors="coerce"
        ).dropna()
        weights = weights[weights != 0.0]
        if len(weights) < minimum_names:
            continue
        stamp = pd.Timestamp(week).normalize()
        if stamp not in forward.index:
            continue
        row = forward.loc[stamp]
        row = pd.to_numeric(row, errors="coerce").reindex(weights.index).dropna()
        if len(row) < minimum_names:
            continue
        ranked_w = weights.loc[row.index].rank()
        ranked_r = row.rank()
        if float(ranked_w.std(ddof=0)) == 0.0 or float(ranked_r.std(ddof=0)) == 0.0:
            continue
        ic = float(np.corrcoef(ranked_w, ranked_r)[0, 1])
        if np.isfinite(ic):
            ics.append((stamp.strftime("%Y-%m-%d"), ic))
    if len(ics) < minimum_names:
        return None
    values = np.array([ic for _, ic in ics], dtype=np.float64)
    standard_error = (
        float(values.std(ddof=1) / np.sqrt(len(values))) if len(values) > 2 else None
    )
    best = max(ics, key=lambda item: item[1])
    worst = min(ics, key=lambda item: item[1])
    return dict(
        horizon_days=int(horizon_days),
        weeks=int(len(values)),
        mean=round(float(values.mean()), 4),
        median=round(float(np.median(values)), 4),
        positive_fraction=round(float((values > 0).mean()), 3),
        t_stat=(
            round(float(values.mean() / standard_error), 2)
            if standard_error and standard_error > 0.0
            else None
        ),
        best_week=[best[0], round(best[1], 4)],
        worst_week=[worst[0], round(worst[1], 4)],
    )
