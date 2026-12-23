"""Apply the frozen V63 regime gates to a measured book over the evaluation scope."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

from crypto_trade.tournament.v63 import regimes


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


def classify_from_design(basket_equity: pd.Series, design: dict) -> list:
    """Single shared helper to classify basket regimes from a frozen design block."""
    cls = design["regimes"]["classification"]
    return regimes.classify_regimes(
        basket_equity,
        block_days=cls["block_weeks"] * 7,
        crash_drawdown=cls["crash_drawdown"],
        crash_return=cls.get("crash_return", -0.15),
        rally_gain=cls["rally_gain"],
    )


def risk_budget_from_design(design: dict) -> regimes.RiskBudget:
    """Construct RiskBudget cleanly from design.json, ignoring unknown future keys."""
    raw = dict(design["regimes"]["risk_budget"])
    allowed = {f.name for f in regimes.dataclasses.fields(regimes.RiskBudget)}
    return regimes.RiskBudget(**{k: v for k, v in raw.items() if k in allowed})


def rally_participation_exempt(design: dict, family: str | None) -> bool:
    """V63-A2: two-tier sleeve mandates. A family mapped to ``market_neutral`` in
    design.regimes.family_tiers is exempt from the rally PARTICIPATION bar (it is mandated to be
    flat — a flat book structurally cannot capture a directional rally). Absent design key, absent
    family, or a ``directional`` tier all keep the bar binding: fail-tight in the strict direction.
    """
    tiers = (design.get("regimes") or {}).get("family_tiers") or {}
    return bool(family) and tiers.get(family) == "market_neutral"


def evaluate_regimes(
    store,
    design,
    book_daily_equity: pd.Series,
    *,
    net_exposure: float,
    declared_net_ratio: float | None = None,
    family: str | None = None,
) -> dict:
    """Classify the basket over the frozen scope and judge the book per regime within the risk budget."""

    classification = design["regimes"]["classification"]
    budget = risk_budget_from_design(design)
    basket = basket_daily_equity(store)
    start, end = _scope_window(design)
    basket = basket.loc[(basket.index >= start) & (basket.index < end)]
    book = book_daily_equity.loc[(book_daily_equity.index >= start) & (book_daily_equity.index < end)]
    book = book / book.iloc[0]
    basket = basket / basket.iloc[0]
    windows = classify_from_design(basket, design)
    exempt = rally_participation_exempt(design, family)
    result = regimes.qualify_regimes(
        book,
        basket,
        windows,
        budget,
        net_exposure=net_exposure,
        declared_net_ratio=declared_net_ratio,
        rally_exempt=exempt,
    )
    result["sleeve_family"] = family
    result["rally_tier_exempt"] = exempt
    result["scope"] = dict(start=start.isoformat(), end=end.isoformat())
    result["block_weeks"] = classification["block_weeks"]

    from . import walkforward

    development_end = pd.Timestamp(design["calendar"]["development"]["end"])
    result["walk_forward"] = walkforward.walk_forward_feedback(
        book,
        basket,
        windows,
        budget,
        visible_end=development_end,
        net_exposure=net_exposure,
        declared_net_ratio=declared_net_ratio,
        rally_exempt=exempt,
    )
    return json.loads(json.dumps(result, allow_nan=False, default=str))


def phase_scorecard(
    store,
    design,
    book_daily_returns: pd.Series,
    *,
    period,
    net_exposure: float = 0.0,
    declared_net_ratio: float | None = None,
    basket: pd.Series | None = None,
    family: str | None = None,
) -> dict:
    """Regime-relative obligations for ONE evaluation window (a phase, not the full scope).

    The V53 holdout gate asked for an absolute Sharpe in a window whose basket fell -65%: it tested
    the market, not the model. This judges the book against the basket path it actually faced:
    crash blocks owe preservation (drawdown/worst-day budgets and a beat-the-basket margin only when
    the block net fell, so V-shaped recovery blocks cannot demand participation), rally blocks owe
    volatility-scaled participation, chop blocks owe carry, and the realized risk budget is checked
    over the same window. Every obligation is structural/relative — no absolute Sharpe anywhere.
    """
    from . import regimes as _regimes

    if basket is None:
        basket = basket_daily_equity(store)
    assert basket is not None
    start, stop = pd.Timestamp(period["start"]), pd.Timestamp(period["end"])
    returns = book_daily_returns.loc[(book_daily_returns.index >= start) & (book_daily_returns.index < stop)]
    returns = returns.dropna()
    # B6 (V63 adversarial): a desk that reports only a handful of days inside a sealed phase —
    # e.g. NaN-sparsified returns — must not be judged on the survivors. Coverage of the phase
    # calendar is a floor of its own; not_run now hard-fails the phase gate.
    expected_days = max(1, (stop - start).days)
    coverage = len(returns) / expected_days
    if coverage < 0.6:
        return dict(status="not_run", reason=f"book covers {coverage:.2f} of phase days (<0.60)",
                    coverage=coverage)
    if len(returns) < 14:
        return dict(status="not_run", reason="insufficient book history in the phase window")
    book = (1.0 + returns).cumprod()
    bsk = basket.loc[(basket.index >= start) & (basket.index < stop)]
    if len(bsk) < 14:
        return dict(status="not_run", reason="insufficient basket history in the phase window")
    # W8: anchor both paths at a synthetic 1.0 the day before the phase so the FIRST recorded
    # return of the phase is visible to window metrics (a day-1 collapse must register). The
    # basket anchor is its real pre-phase close, not a duplicated level.
    book = pd.concat([pd.Series([1.0], index=[book.index[0] - pd.Timedelta(days=1)]), book])
    prior = basket.loc[basket.index < start]
    anchor = float(prior.iloc[-1]) if len(prior) else float(bsk.iloc[0])
    bsk = pd.concat([pd.Series([anchor], index=[bsk.index[0] - pd.Timedelta(days=1)]), bsk])
    book = book / book.iloc[0]
    bsk = bsk / bsk.iloc[0]
    windows = [
        w for w in classify_from_design(bsk, design)
        if w.end > book.index[0] and w.start < book.index[-1]
    ]
    if not windows:
        return dict(status="not_run", reason="no complete regime block inside the phase window")
    budget = risk_budget_from_design(design)
    result = _regimes.qualify_regimes(
        book,
        bsk,
        windows,
        budget,
        net_exposure=net_exposure,
        declared_net_ratio=declared_net_ratio,
        rally_exempt=rally_participation_exempt(design, family),
    )
    # JSON-safe block table (Timestamps -> ISO); the report embeds this verbatim.
    result = json.loads(json.dumps(result, allow_nan=False, default=str))
    failures = []
    for verdict in result["windows"]:
        if verdict["passed"]:
            continue
        for name in verdict["failures"]:
            failures.append(f"{verdict['regime']}:{name}@{pd.Timestamp(verdict['start']).date()}")
    for name in result["risk"]["failures"]:
        failures.append(f"risk:{name}")
    for token in result.get("aggregate_failures", []):
        failures.append(f"scorecard:{token}")
    return dict(
        status="passed" if result["passed"] else "failed",
        regimes=result["regimes"],
        risk=result["risk"],
        windows=result["windows"],
        failures=failures,
        period=dict(start=start.isoformat(), end=stop.isoformat(), end_exclusive=True),
        window_days=int(len(returns)),
    )
