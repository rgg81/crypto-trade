"""Improvements 6 and 2: per-regime alpha versus the basket, and a generalization score.

V27 ranked books by development Sharpe, which rewarded fitting the visible rally. V36 judges a book
by what it adds over the basket *in each regime* (alpha, not rally-inflated absolute Sharpe) and ranks
by its worst regime plus a penalty for forward decay. A book that is brilliant in one window and dead
in the next must not outrank a book that is modest but robust everywhere.

These are scoring primitives, not frozen weights: ``decay_weight`` and the aggregation are design
parameters to freeze before the field, never tuned to make a favourite book win.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from crypto_trade.tournament.v27 import regimes as _regimes

TRADING_DAYS = 365.0


def _sharpe(daily: pd.Series) -> float:
    daily = daily.dropna()
    if len(daily) < 2:
        return 0.0
    sd = float(daily.std(ddof=1))
    if sd <= 1e-12:
        return 0.0
    return float(daily.mean() / sd * np.sqrt(TRADING_DAYS))


def per_regime_metrics(book_equity: pd.Series, basket_equity: pd.Series, windows: list) -> list:
    """Per-window book return, basket return, alpha (excess over basket) and book Sharpe.

    Alpha is the book's return minus the basket's over the same window — what the book adds over
    simply holding the market, independent of whether the market rose or fell.
    """

    rows = []
    for window in windows:
        book = book_equity.loc[window.start : window.end]
        basket = basket_equity.loc[window.start : window.end]
        if len(book) < 2 or len(basket) < 2:
            continue
        book_return = float(book.iloc[-1] / book.iloc[0] - 1.0)
        basket_return = float(basket.iloc[-1] / basket.iloc[0] - 1.0)
        # Beta-adjusted alpha: subtract the book's market exposure times the basket move, so a book
        # is credited for skill, not for leverage. Raw excess (book - basket) penalizes the beta the
        # rally gate rewards and rewards leverage as if it were alpha (adversarial follow-up).
        book_daily = book.pct_change().dropna()
        basket_daily = basket.pct_change().dropna()
        aligned = pd.concat([book_daily, basket_daily], axis=1).dropna()
        variance = float(aligned.iloc[:, 1].var(ddof=1)) if len(aligned) > 1 else 0.0
        beta = (
            float(aligned.iloc[:, 0].cov(aligned.iloc[:, 1]) / variance)
            if variance > 1e-18
            else 0.0
        )
        rows.append(
            dict(
                start=window.start,
                end=window.end,
                regime=window.regime,
                book_return=book_return,
                basket_return=basket_return,
                beta=beta,
                raw_alpha=book_return - basket_return,
                alpha=book_return - beta * basket_return,
                book_sharpe=_sharpe(book.pct_change()),
                book_drawdown=_regimes._drawdown(book),
            )
        )
    return rows


def regime_alpha_summary(window_metrics: list) -> dict:
    """Aggregate per-window alpha by regime: worst window and mean, so one bad window is visible."""

    summary = {}
    for regime in ("crash", "rally", "chop"):
        rows = [row for row in window_metrics if row["regime"] == regime]
        if not rows:
            continue
        alphas = [row["alpha"] for row in rows]
        sharpes = [row["book_sharpe"] for row in rows]
        summary[regime] = dict(
            windows=len(rows),
            worst_alpha=float(min(alphas)),
            mean_alpha=float(np.mean(alphas)),
            worst_sharpe=float(min(sharpes)),
            mean_sharpe=float(np.mean(sharpes)),
        )
    return summary


def generalization_score(
    *,
    development_sharpe: float,
    holdout_sharpe: float,
    regime_alphas: dict,
    catchup_sharpe: float | None = None,
    decay_weight: float = 0.5,
) -> dict:
    """Rank a book by its worst regime, penalizing forward decay (improvement 2).

    ``worst_regime_sharpe`` is the minimum mean-Sharpe across the regimes the book was measured in —
    the weakest market condition. ``forward_decay`` is the drop from development to holdout Sharpe
    (and onward to catch-up when present); a positive drop is overfitting and is penalized. Both terms
    are in Sharpe units, so the penalty is commensurate with the worst-regime score. ``decay_weight``
    is a design parameter to freeze, not a knob to tune per book.
    """

    if not regime_alphas:
        worst_sharpe = float("-inf")
        worst_alpha = float("-inf")
        worst_regime = None
    else:
        worst_regime = min(regime_alphas, key=lambda r: regime_alphas[r]["mean_sharpe"])
        worst_sharpe = float(regime_alphas[worst_regime]["mean_sharpe"])
        worst_alpha = float(regime_alphas[worst_regime]["mean_alpha"])
    decay_dev_hold = max(0.0, float(development_sharpe) - float(holdout_sharpe))
    decay_hold_catch = (
        max(0.0, float(holdout_sharpe) - float(catchup_sharpe))
        if catchup_sharpe is not None
        else 0.0
    )
    forward_decay = decay_dev_hold + decay_hold_catch
    # Both terms are in Sharpe units: the worst-regime mean Sharpe minus a Sharpe-unit decay penalty.
    # (Mixing return-scale alpha with Sharpe-scale decay let the penalty dominate any alpha.)
    score = worst_sharpe - decay_weight * forward_decay
    return dict(
        score=float(score),
        worst_regime=worst_regime,
        worst_regime_sharpe=worst_sharpe,
        worst_regime_alpha=worst_alpha,
        forward_decay=float(forward_decay),
        decay_dev_holdout=float(decay_dev_hold),
        decay_holdout_catchup=float(decay_hold_catch),
        decay_weight=float(decay_weight),
    )


def rank_books(books: list, *, decay_weight: float = 0.5) -> list:
    """Rank a field by generalization score, best first.

    Each book is a dict with ``team``, ``development_sharpe``, ``holdout_sharpe``, optional
    ``catchup_sharpe`` and ``regime_alphas`` (from :func:`regime_alpha_summary`). Books with no regime
    evidence sort last. Ties break on the smaller forward decay, then the higher worst-regime alpha.
    """

    scored = []
    for book in books:
        result = generalization_score(
            development_sharpe=book["development_sharpe"],
            holdout_sharpe=book["holdout_sharpe"],
            catchup_sharpe=book.get("catchup_sharpe"),
            regime_alphas=book.get("regime_alphas", {}),
            decay_weight=decay_weight,
        )
        scored.append(dict(book=book, **result))
    scored.sort(
        key=lambda r: (
            r["worst_regime"] is None,
            -r["score"],
            r["forward_decay"],
            -r["worst_regime_sharpe"],
        )
    )
    return scored