"""Apply the frozen regime gates to a measured book over the evaluation scope.

The basket is the equal-weight declared universe, compounded daily. Regimes are classified from the
basket's own path over the frozen evaluation scope (development + holdout + catch-up), and the book is
judged crash / rally / chop within a risk budget — never one blended Sharpe. This is a post-processing
layer on a measurement: it reads the book's daily equity and the store, and reuses ``regimes`` for the
classification and gates (one implementation).
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v36 import regimes


def basket_daily_equity(store) -> pd.Series:
    """Equal-weight the declared members each day and compound; the benchmark the gates judge against."""

    close = np.load(store.root / "bars/close.npy", mmap_mode="r")
    hours = np.load(store.root / "hours.npy")
    symbols = list(store.symbols)
    membership = pd.read_parquet(store.root / "membership.parquet")
    membership["week"] = pd.to_datetime(membership["week"], utc=True)
    hours_dt = pd.to_datetime(hours, unit="us", utc=True)
    day_labels = hours_dt.normalize()
    last_of_day = {}
    for index, day in enumerate(day_labels):
        last_of_day[day] = index
    unique_days = pd.DatetimeIndex(sorted(last_of_day))
    daily_close = close[[last_of_day[day] for day in unique_days], :]
    daily_return = daily_close[1:] / daily_close[:-1] - 1.0
    members_by_week = {
        week: [symbols.index(s) for s in group["symbol"] if s in symbols]
        for week, group in membership.groupby("week")
    }
    basket_returns = []
    for i in range(1, len(unique_days)):
        day = unique_days[i]
        week = day - pd.Timedelta(days=day.weekday())
        cols = members_by_week.get(week, [])
        row = daily_return[i - 1, cols] if cols else np.array([])
        finite = row[np.isfinite(row)]
        basket_returns.append(float(finite.mean()) if finite.size else 0.0)
    equity = np.cumprod(1.0 + np.asarray(basket_returns))
    return pd.Series(equity, index=unique_days[1:], name="basket")


def _scope_window(design) -> tuple:
    scope = design["regimes"]["evaluation_scope"]
    starts = [pd.Timestamp(design["calendar"][phase]["start"]) for phase in scope]
    ends = [pd.Timestamp(design["calendar"][phase]["end"]) for phase in scope]
    return min(starts), max(ends)


def evaluate_regimes(store, design, book_daily_equity: pd.Series, *, net_exposure: float) -> dict:
    """Classify the basket over the frozen scope and judge the book per regime within the risk budget."""

    classification = design["regimes"]["classification"]
    budget = regimes.RiskBudget(**design["regimes"]["risk_budget"])
    basket = basket_daily_equity(store)
    start, end = _scope_window(design)
    basket = basket.loc[(basket.index >= start) & (basket.index < end)]
    book = book_daily_equity.loc[(book_daily_equity.index >= start) & (book_daily_equity.index < end)]
    book = book / book.iloc[0]
    basket = basket / basket.iloc[0]
    windows = regimes.classify_regimes(
        basket,
        block_days=classification["block_weeks"] * 7,
        crash_drawdown=classification["crash_drawdown"],
        rally_gain=classification["rally_gain"],
    )
    result = regimes.qualify_regimes(book, basket, windows, budget, net_exposure=net_exposure)
    result["scope"] = dict(start=start.isoformat(), end=end.isoformat())
    result["block_weeks"] = classification["block_weeks"]
    # V36 improvement 1: walk-forward training signal. Show the team its per-regime performance on the
    # RESEARCH-VISIBLE windows only (fail-closed at the development end), so it can repair the book
    # while it still can. The full-scope verdicts above remain the final gate; this never exposes the
    # holdout/catch-up during research.
    from . import walkforward

    development_end = pd.Timestamp(design["calendar"]["development"]["end"])
    result["walk_forward"] = walkforward.walk_forward_feedback(
        book, basket, windows, budget, visible_end=development_end, net_exposure=net_exposure
    )
    # Window boundaries are pandas Timestamps; the report is canonical JSON, so normalise once.
    return json.loads(json.dumps(result, allow_nan=False, default=str))