"""V62 Mandatory Pooled Signal Test: beta-neutralized multi-block alpha with down-regime floor.

V36's unscaled 4-block test subtracted a ~75%-vol unscaled crypto basket from an ~8%-vol book
across df=3 with Bonferroni alpha/12 (t_crit = 6.21), leaving 0/12 teams certifiable even at
+57%/yr unseen excess. Furthermore, naively subtracting ``(sd_b / sd_m) * basket`` from a zero-beta
all-weather book assumes corr=+1 and injects massive artificial bull/bear square-wave variance
across blocks.

V62 fixes statistical power without loosening Type-I rigor:
1. Static OLS beta neutralization (``vol_matched=True`` / ``beta_neutral``): estimates a single
   constant passive market beta ``beta = cov(b, m) / var(m)`` over the evaluation window and tests
   ``alpha_t = b_t - beta * m_t`` with exact reduced degrees of freedom ``df = groups - 2``.
   - Any passive buy-and-hold (long OR short, at ANY leverage c) yields ``alpha_t == 0`` identically
     and can NEVER certify.
   - Low-vol market-neutral, carry, trend, and convex books retain full signal-to-noise ratio
     without artificial market-swing variance pollution.
   - Companion per-block ``vol_matched_annual_excess`` is also computed and reported.
2. Higher disjoint block resolution (default ``groups=24``, clamped to ``>= 7`` days per block,
   retaining strict Bonferroni ``alpha / field_denominator``): cuts ``t_crit`` from ``6.21`` (df=3)
   to ``2.91`` (df=22) while keeping ~15-35 day non-overlapping blocks free of short-horizon lag.
3. Down-regime consistency floor (``require_down_regime_nonnegative=True``): down-market blocks
   must have non-negative average alpha AND overall book return must be non-negative, preventing
   bull-only overfitting or net-losing crash-shrinkage books from certifying.
4. Economic materiality floor (``min_annual_excess=2%/yr``).
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from scipy.stats import t as _t_dist


def _t_critical(df: int, alpha: float) -> float:
    return float(_t_dist.ppf(1.0 - alpha, df))


def pooled_signal_test(
    book_daily: pd.Series,
    basket_daily: pd.Series,
    *,
    groups: int = 24,
    field_denominator: int = 12,
    alpha: float = 0.05,
    min_annual_excess: float = 0.02,
    vol_matched: bool = True,
    require_down_regime_nonnegative: bool = True,
) -> dict:
    """Field-adjusted grouped-mean t-test on beta-neutralized daily alpha over the basket."""

    aligned = pd.concat([book_daily, basket_daily], axis=1).dropna()
    n = len(aligned)
    min_groups = 3 if vol_matched else 2
    if n < min_groups * 2:
        return dict(
            verdict="inconclusive",
            reason="too few observations to group",
            mean_excess=None,
            annual_excess=None,
            lower_bound=None,
            upper_bound=None,
            groups=0,
            beta=None,
            vol_matched=vol_matched,
            vol_matched_annual_excess=None,
            down_regime_mean_excess=None,
        )

    b_all = aligned.iloc[:, 0].to_numpy(dtype=float)
    m_all = aligned.iloc[:, 1].to_numpy(dtype=float)

    eff_groups = min(int(groups), max(min_groups, n // 7))
    if eff_groups < min_groups:
        eff_groups = min_groups

    if vol_matched:
        var_m = float(np.var(m_all, ddof=1))
        if var_m > 1e-15:
            beta = float(np.cov(b_all, m_all, ddof=1)[0, 1] / var_m)
        else:
            beta = 0.0
        alpha_series = b_all - beta * m_all
    else:
        beta = 1.0
        alpha_series = b_all - m_all

    bounds = np.linspace(0, n, eff_groups + 1).astype(int)
    group_means: list[float] = []
    down_group_means: list[float] = []
    vm_group_means: list[float] = []
    for i in range(eff_groups):
        a_blk = alpha_series[bounds[i] : bounds[i + 1]]
        b_blk = b_all[bounds[i] : bounds[i + 1]]
        m_blk = m_all[bounds[i] : bounds[i + 1]]
        if len(a_blk) < 2:
            continue
        mu = float(np.mean(a_blk))
        group_means.append(mu)
        sd_b = float(np.std(b_blk, ddof=1))
        sd_m = float(np.std(m_blk, ddof=1))
        if sd_m > 1e-15:
            vm_group_means.append(float(np.mean(b_blk - m_blk * (sd_b / sd_m))))
        basket_block_ret = float(np.prod(1.0 + m_blk) - 1.0)
        if basket_block_ret < 0.0:
            down_group_means.append(mu)

    df = len(group_means) - (2 if vol_matched else 1)
    if df < 1:
        return dict(
            verdict="inconclusive",
            reason="too few usable groups",
            mean_excess=None,
            annual_excess=None,
            lower_bound=None,
            upper_bound=None,
            groups=len(group_means),
            beta=beta,
            vol_matched=vol_matched,
            vol_matched_annual_excess=None,
            down_regime_mean_excess=None,
        )

    gm = np.asarray(group_means, dtype=float)
    mean = float(gm.mean())
    se = float(gm.std(ddof=1) / np.sqrt(len(gm)))
    individual_alpha = alpha / max(1, field_denominator)
    critical = _t_critical(df, individual_alpha)
    lower = mean - critical * se
    upper = mean + critical * se
    annual_excess = mean * 365.0
    raw_book_annual = float(np.mean(b_all) * 365.0)
    down_mean = float(np.mean(down_group_means)) if down_group_means else None
    vm_annual = float(np.mean(vm_group_means) * 365.0) if vm_group_means else None

    reason = None
    down_ok = (not require_down_regime_nonnegative) or (down_mean is None) or (down_mean >= 0.0)
    book_nonneg = (not require_down_regime_nonnegative) or (raw_book_annual >= 0.0)
    if lower > 0.0 and annual_excess >= min_annual_excess and down_ok and book_nonneg:
        verdict = "certified"
    elif upper < 0.0:
        verdict = "evidence against"
    else:
        verdict = "inconclusive"
        if lower > 0.0 and annual_excess < min_annual_excess:
            reason = (
                f"statistically positive but annualized alpha {annual_excess:.4f} is below the "
                f"materiality floor {min_annual_excess:.4f}"
            )
        elif lower > 0.0 and not down_ok:
            reason = (
                f"positive overall but down-regime mean alpha ({down_mean * 365.0:+.4f}/yr) is negative"
            )
        elif lower > 0.0 and not book_nonneg:
            reason = (
                f"positive beta-adjusted alpha but total realized book return ({raw_book_annual:+.4f}/yr) is negative"
            )

    return dict(
        verdict=verdict,
        mean_excess=mean,
        annual_excess=annual_excess,
        raw_book_annual_return=raw_book_annual,
        beta=beta,
        vol_matched_annual_excess=vm_annual,
        min_annual_excess=min_annual_excess,
        lower_bound=float(lower),
        upper_bound=float(upper),
        standard_error=se,
        groups=len(gm),
        degrees_of_freedom=df,
        group_means=[float(x) for x in gm],
        vol_matched=vol_matched,
        down_regime_blocks=len(down_group_means),
        down_regime_mean_excess=down_mean,
        require_down_regime_nonnegative=require_down_regime_nonnegative,
        field_denominator=field_denominator,
        individual_alpha=individual_alpha,
        critical_value=critical,
        reason=reason,
    )


def certify(book_daily: pd.Series, basket_daily: pd.Series, **kwargs) -> bool:
    """A book is a strategy only if the V62 pooled signal test certifies it."""

    return pooled_signal_test(book_daily, basket_daily, **kwargs)["verdict"] == "certified"
