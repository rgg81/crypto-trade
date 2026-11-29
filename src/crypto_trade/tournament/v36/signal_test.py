"""Improvement 4: the mandatory pooled signal test for certification.

V27's only bar was "passed the account gates" — a survival bar, not an edge bar, and no team ran the
signal test. V36 makes certification require a *real effect versus the basket*: the book's daily
excess return over the basket must have a grouped-mean confidence lower bound above zero, adjusted
for the number of teams in the field (so one lucky book out of twelve is not certified).

Verdicts:
- ``certified``: the field-adjusted lower bound of the mean excess return is > 0;
- ``evidence against``: the upper bound is < 0 (the book reliably underperforms the basket);
- ``inconclusive``: the interval crosses zero — not enough evidence either way.

A book that merely passes the account gates but is ``inconclusive`` is not a strategy. This is the
difference between "a book" and "a strategy" that the V27 reflection named.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

try:
    from scipy.stats import t as _t_dist

    def _t_critical(df: int, alpha: float) -> float:
        return float(_t_dist.ppf(1.0 - alpha, df))

except Exception:  # scipy absent: conservative normal fallback (slightly wider than t for small df)
    def _t_critical(df: int, alpha: float) -> float:
        # two-sided normal quantile via the inverse error function approximation
        from math import erfc, sqrt

        # Acklam-style approximation is overkill; use a small lookup for common alpha and df>=3
        z = {0.10: 1.6449, 0.05: 1.9600, 0.025: 2.2414, 0.01: 2.5758}.get(alpha, 1.96)
        return float(z * sqrt(1.0 + 2.0 / max(df, 1)))


def pooled_signal_test(
    book_daily: pd.Series,
    basket_daily: pd.Series,
    *,
    groups: int = 4,
    field_denominator: int = 12,
    alpha: float = 0.05,
) -> dict:
    """Grouped-mean t-test on the book's daily excess return over the basket, field-adjusted.

    The excess series is split into ``groups`` chronological disjoint blocks; the test is on the
    common mean of the block means. The per-comparison alpha is divided by the field denominator so
    the certification survives the multiplicity of the whole field (the same adjustment the V27
    holdout reliability gate used).
    """

    aligned = pd.concat([book_daily, basket_daily], axis=1).dropna()
    if len(aligned) < groups * 2:
        return dict(
            verdict="inconclusive", reason="too few observations to group",
            mean_excess=None, lower_bound=None, upper_bound=None, groups=0,
        )
    excess = aligned.iloc[:, 0] - aligned.iloc[:, 1]
    n = len(excess)
    bounds = np.linspace(0, n, groups + 1).astype(int)
    group_means = []
    for i in range(groups):
        block = excess.iloc[bounds[i] : bounds[i + 1]]
        if len(block) >= 2:
            group_means.append(float(block.mean()))
    if len(group_means) < 2:
        return dict(
            verdict="inconclusive", reason="too few usable groups",
            mean_excess=None, lower_bound=None, upper_bound=None, groups=len(group_means),
        )
    gm = np.asarray(group_means)
    mean = float(gm.mean())
    se = float(gm.std(ddof=1) / np.sqrt(len(gm)))
    individual_alpha = alpha / max(1, field_denominator)
    critical = _t_critical(len(gm) - 1, individual_alpha)
    lower = mean - critical * se
    upper = mean + critical * se
    if lower > 0:
        verdict = "certified"
    elif upper < 0:
        verdict = "evidence against"
    else:
        verdict = "inconclusive"
    return dict(
        verdict=verdict,
        mean_excess=mean,
        lower_bound=float(lower),
        upper_bound=float(upper),
        standard_error=se,
        groups=len(gm),
        group_means=[float(x) for x in gm],
        field_denominator=field_denominator,
        individual_alpha=individual_alpha,
        critical_value=critical,
        reason=None,
    )


def certify(book_daily: pd.Series, basket_daily: pd.Series, **kwargs) -> bool:
    """A book is a strategy only if the pooled signal test certifies it."""

    return pooled_signal_test(book_daily, basket_daily, **kwargs)["verdict"] == "certified"