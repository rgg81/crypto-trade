"""Organizer-side V36 field evaluation: reward generalization, not development fit.

The V27 field proved the machinery measures generalization honestly but rewarded development fit, so
teams overfit development. V36 ranks the measured books by their worst-regime performance minus a
forward-decay penalty, and certifies a winner only when the pooled field-adjusted signal test shows a
statistically significant AND economically material excess over the basket. Passing the account gates
is necessary, not sufficient.

This module is pure (daily equity in, verdicts out) so it is unit-testable without a live round, and it
reuses the single implementations in ``regime_scoring`` and ``signal_test`` rather than re-deriving them.
"""

from __future__ import annotations

import pandas as pd

from crypto_trade.tournament.v27 import regimes as _regimes
from crypto_trade.tournament.v36 import regime_scoring, signal_test


def _phase_sharpe(equity: pd.Series, start, end) -> float:
    window = equity.loc[pd.Timestamp(start) : pd.Timestamp(end)]
    if len(window) < 2:
        return float("nan")
    return regime_scoring._sharpe(window.pct_change())


def evaluate_book(
    book_daily: pd.Series,
    basket_daily: pd.Series,
    windows: list,
    design: dict,
    *,
    development_sharpe: float,
    holdout_sharpe: float,
    catchup_sharpe: float | None = None,
) -> dict:
    """Generalization score + signal-test certification for one measured book.

    ``windows`` are the frozen regime windows (the final gate may use the full dev+holdout+catchup
    scope; research feedback must only ever be given the research-visible subset — see walkforward).
    """

    gen = design["generalization"]
    metrics = regime_scoring.per_regime_metrics(book_daily, basket_daily, windows)
    alphas = regime_scoring.regime_alpha_summary(metrics)
    score = regime_scoring.generalization_score(
        development_sharpe=development_sharpe,
        holdout_sharpe=holdout_sharpe,
        catchup_sharpe=catchup_sharpe,
        regime_alphas=alphas,
        decay_weight=gen["decay_weight"],
    )
    st = gen["signal_test"]
    certification = signal_test.pooled_signal_test(
        book_daily.pct_change().dropna(),
        basket_daily.pct_change().dropna(),
        groups=st["groups"],
        field_denominator=design["roster"]["field_denominator"],
        alpha=st["alpha"],
        min_annual_excess=st["min_annual_excess"],
    )
    return dict(
        score=score,
        regime_alphas=alphas,
        certification=certification,
        certified=certification["verdict"] == "certified",
    )


def rank_field(evaluations: dict) -> list:
    """Rank team -> evaluate_book results by generalization score; uncertified books cannot win.

    A book that is not signal-test certified is ineligible to win regardless of its score — the V27
    lesson that a development-brilliant book with no reliable forward edge is not a strategy.
    """

    rows = []
    for team, ev in evaluations.items():
        rows.append(
            dict(
                team=team,
                score=ev["score"]["score"],
                worst_regime=ev["score"]["worst_regime"],
                forward_decay=ev["score"]["forward_decay"],
                certified=ev["certified"],
                verdict=ev["certification"]["verdict"],
            )
        )
    rows.sort(key=lambda r: (not r["certified"], -r["score"], r["forward_decay"]))
    return rows
