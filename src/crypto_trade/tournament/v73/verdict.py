"""The V68 verdict (PLAN.md, "How it is decided"): plain functions of daily net returns.

The holdout chooses the members and their shares. The catchup then tests that one book once.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np
import pandas as pd

from crypto_trade.tournament.v65.verdict import (
    BLOCK_DAYS,
    MAXIMUM_CONDITION_LOSS,
    MAXIMUM_DRAWDOWN,
    TARGET_VOLATILITY,
    conditions,
    sharpe,
    visible_volatility,
)
from crypto_trade.tournament.v66.verdict import combine

KINDS = ("crash", "rally", "flat")
CONFIDENCE = 0.95
_YEAR = 365
NEVER = -99.0  # the t-value of a tournament that ends without a final book

# V71 law P1: a book is PROVEN only if EVERY honest weight of its members clears the line.
# The weights are frozen in design.json before the seal is opened; nothing here chooses after.
WEIGHT_SETS = ("unique-over-volatility", "inverse-volatility", "equal")


def shares(members, results: Mapping, volatility: Mapping[str, float], weight_set: str) -> dict:
    """Each member's share of the money under one frozen weight set. They are not mixed."""

    if weight_set == "unique-over-volatility":
        size = {team: results[team]["unique"] / volatility[team] for team in members}
    elif weight_set == "inverse-volatility":
        size = {team: 1.0 / volatility[team] for team in members}
    elif weight_set == "equal":
        size = {team: 1.0 for team in members}
    else:
        raise ValueError(f"unknown weight set: {weight_set}")
    total = sum(size.values())
    return {team: value / total for team, value in size.items()} if total > 0 else {}


def diverse(joiners, own: Mapping[str, pd.Series], cap: float) -> list:
    """Keep books that move apart: greedy by unique Sharpe, pairwise correlation at most cap.

    Members are chosen on the holdout either way; the cap only decides WHICH of the passing
    books carry money, so a verdict cannot rest on two teams' one idea wearing two names.
    """

    kept = []
    for team in sorted(joiners, key=lambda t: -own[t].mean() / max(own[t].std(), 1e-12)):
        if all(own[team].corr(own[other]) <= cap for other in kept):
            kept.append(team)
    return kept


def final_book(
    results: Mapping[str, Mapping],
    volatility: Mapping[str, float],
    *,
    own: Mapping[str, pd.Series] | None = None,
    cap: float | None = None,
    weight_sets: Sequence[str] = WEIGHT_SETS,
) -> dict:
    """The V71 final book: members after the diversity cap, shares under every weight set."""

    joiners = [
        team for team in sorted(results)
        if results[team]["joins"] and volatility[team] > 0
    ]
    members = diverse(joiners, own, cap) if own is not None and cap else joiners
    return {
        "members": members,
        "dropped": [team for team in joiners if team not in members],
        "shares": {name: shares(members, results, volatility, name) for name in weight_sets},
    }


def beyond_market(daily: pd.Series, average: pd.Series) -> pd.Series:
    """What is left of a book's returns after removing the average of the coins by regression."""

    if not daily.index.equals(average.index) or not np.isfinite(average.to_numpy()).all():
        raise ValueError("the average does not cover exactly the book's days")
    spread = float(average.var(ddof=0))
    slope = float(np.cov(daily, average, ddof=0)[0, 1]) / spread if spread > 0 else 0.0
    return daily - slope * average


def unique(daily: pd.Series, average: pd.Series) -> float:
    return sharpe(beyond_market(daily, average))


def by_kind(parts: Sequence[tuple[pd.Series, pd.Series]]) -> dict[str, float]:
    """Unique Sharpe in crash, rally and flat quarters over ``parts``, pairs of book and average.

    Recorded in every round as the shadow score (V68's rule). It no longer decides the rank.
    """

    own = pd.concat([beyond_market(daily, average) for daily, average in parts])
    kind = pd.concat([conditions(average) for _, average in parts])
    return {name: sharpe(own[kind == name]) for name in KINDS if (kind == name).any()}


def by_era(daily: pd.Series, average: pd.Series, eras) -> dict[str, float]:
    """Unique Sharpe inside each named block of the graded window.

    V73 folds the graded window into five 36-week blocks and scores them with fold_score
    (mean − std). V68's plain average (rho −0.17 vs its seal) and V71's era-minimum
    (rho −0.23 vs its seal) are both recorded history: neither predicted generalization,
    and this edition measures the new statistic's rho honestly, whatever its sign.
    """

    found = {}
    for name, start, end in eras:
        window = (daily.index >= pd.Timestamp(start, tz="UTC")) & (
            daily.index < pd.Timestamp(end, tz="UTC")
        )
        if window.sum() > 30:
            found[name] = sharpe(beyond_market(daily[window], average[window]))
    return found


def spearman(a: Mapping[str, float], b: Mapping[str, float]) -> float:
    """Rank correlation over the shared keys — the honest rho the seals are audited with.

    Written out (rank then Pearson) so no statistics package stands between the number and
    the reader. nan when the ranks are degenerate; the caller reports what it sees.
    """

    keys = sorted(set(a) & set(b))
    if len(keys) < 3:
        return float("nan")
    def ranks(values: Mapping[str, float]) -> list[float]:
        order = sorted(keys, key=lambda k: values[k])
        out = {k: float(i) for i, k in enumerate(order)}
        return [out[k] for k in keys]
    x, y = np.asarray(ranks(a)), np.asarray(ranks(b))
    if x.std() == 0 or y.std() == 0:
        return float("nan")
    return float(np.corrcoef(x, y)[0, 1])


def fold_score(blocks: Mapping[str, float]) -> float:
    """Law P3-V73: the certainty-adjusted seasonality, mean minus std of the block Sharpes.

    A book that earns in most seasons and leans on none. Noisier than an average by
    construction — accepted: it steers teams, the sealed windows decide the verdict.
    """

    values = np.array(list(blocks.values()), dtype=float)
    if not values.size:
        return NEVER
    spread = float(values.std(ddof=1)) if values.size > 1 else 0.0
    return float(values.mean() - spread)


def prequential(
    dailies: Mapping[str, pd.Series],
    average: pd.Series,
    members,
    *,
    split: pd.Timestamp,
    weight_set: str,
) -> dict:
    """Law P2: weights fitted on the FIRST half only, then scored on the second.

    The number a forward desk is judged against: what the rule earns on data it did not use
    to set the weights. Reported beside the descriptive full-window Sharpe, never instead of it.
    """

    first = {t: s[s.index < split] for t, s in dailies.items()}
    second = {t: s[s.index >= split] for t, s in dailies.items()}
    average = average[average.index < split]
    fitted = {
        t: {"joins": True,
            "unique": sharpe(beyond_market(first[t], average)),
            } for t in members
    }
    vol = {t: float(first[t].std(ddof=1) * _YEAR ** 0.5) for t in members}
    share = shares(members, fitted, vol, weight_set)
    alone = None
    for team in members:
        leg = share[team] * second[team]
        alone = leg if alone is None else alone + leg
    if alone is None:
        alone = pd.Series(dtype=float)
    value = sharpe(alone) if len(alone) > 30 else NEVER
    return {
        "weight_set": weight_set,
        "fit_days": len(average[:split]) - 1,
        "score_days": len(alone),
        "sharpe": value,
        "t_value": value * (len(alone) / _YEAR) ** 0.5 if len(alone) > 30 else None,
        "total": float((1 + alone).prod() - 1),
        "shares": share,
    }


def joins(
    daily: pd.Series, average: pd.Series, safety: Mapping[str, bool], always_short: float
) -> dict:
    """Does a book join the final book? ``always_short`` is the unique Sharpe of that book."""

    found = {"sharpe": sharpe(daily), "unique": unique(daily, average)}
    failed = [name for name, passed in safety.items() if not passed]
    failed += [name for name, value in found.items() if value <= 0]
    if found["unique"] <= always_short:
        failed.append("always short")
    return dict(joins=not failed, failed=failed, **found)


def line_of_luck(
    plain: np.ndarray,
    own: np.ndarray,
    holdout_days: int,
    *,
    tournaments: int,
    block_days: int,
    seed: int,
) -> float:
    """The t-value that 95% of tournaments without skill stay below.

    ``plain`` and ``own`` hold the teams' daily returns, one column per book, before and after
    removing the market. Their averages are set to zero, so none has skill, but they still move
    together as they do in truth. Each make-believe tournament draws blocks of days, the same for
    all books. Those with both Sharpe ratios above zero in the holdout join, with the real shares.
    """

    rng, found = np.random.default_rng(seed), []
    traded = plain.std(axis=0) > 0
    plain, own = plain[:, traded], own[:, traded]
    plain, own = ((x - x.mean(axis=0)) / x.std(axis=0, ddof=1) for x in (plain, own))
    days = len(plain)
    for _ in range(tournaments):
        starts = rng.integers(0, days - block_days + 1, -(-days // block_days))
        rows = (starts[:, None] + np.arange(block_days)).ravel()[:days]
        sample, alone = plain[rows], own[rows[:holdout_days]]
        share = alone.mean(axis=0) / alone.std(axis=0, ddof=1)
        share = np.where((sample[:holdout_days].mean(axis=0) > 0) & (share > 0), share, 0.0)
        book = sample @ share
        found.append(book.mean() / book.std(ddof=1) * days**0.5 if share.any() else NEVER)
    return float(np.quantile(found, CONFIDENCE))


def proof(
    holdout: tuple[pd.Series, pd.Series, pd.Series],
    catchup: tuple[pd.Series, pd.Series, pd.Series],
    *,
    volatility: float,
    luck: float,
) -> dict:
    """The final book's verdict. Each period is ``(hourly equity from 1, daily, average)``.

    ``volatility`` is the book's on the teams' futures years; drawdown and losses are measured at
    10% volatility over both periods together.
    """

    if not volatility > 0:
        raise ValueError("the book must have traded before")
    scale = TARGET_VOLATILITY / volatility
    hourly = np.concatenate([_returns(period[0]) for period in (holdout, catchup)])
    path = np.cumprod(1 + scale * hourly)
    drawdown = float((1 - path / np.maximum(np.maximum.accumulate(path), 1.0)).max())
    daily = pd.concat([holdout[1], catchup[1]])
    kind = pd.concat([conditions(holdout[2]), conditions(catchup[2])])
    if not daily.index.equals(kind.index) or not daily.index.is_unique:
        raise ValueError("the periods must follow each other without a common day")
    losses = ((1 + scale * daily).groupby(kind).prod() - 1).to_dict()
    t_value = sharpe(daily) * (len(daily) / _YEAR) ** 0.5
    failed = [f"loss in {name}" for name, x in losses.items() if x < -MAXIMUM_CONDITION_LOSS]
    if drawdown >= MAXIMUM_DRAWDOWN:
        failed.append("drawdown")
    if t_value <= luck:
        failed.append("luck")
    catchup_sharpe = sharpe(catchup[1])
    verdict = "failed" if catchup_sharpe <= 0 else "positive" if failed else "proven"
    return dict(
        verdict=verdict,
        failed=failed,
        catchup_sharpe=catchup_sharpe,
        holdout_sharpe=sharpe(holdout[1]),
        t_value=t_value,
        luck=luck,
        drawdown=drawdown,
        conditions=losses,
        catchup_total=float(catchup[0].iloc[-1] - 1),
        holdout_total=float(holdout[0].iloc[-1] - 1),
    )


def _returns(equity: pd.Series) -> np.ndarray:
    """Between consecutive points of an equity curve that starts at 1 before its first point."""

    values = equity.to_numpy(float)
    return values / np.r_[1.0, values[:-1]] - 1


__all__ = [
    "BLOCK_DAYS",
    "KINDS",
    "beyond_market",
    "by_kind",
    "combine",
    "conditions",
    "final_book",
    "fold_score",
    "spearman",
    "joins",
    "line_of_luck",
    "proof",
    "sharpe",
    "unique",
    "visible_volatility",
]
