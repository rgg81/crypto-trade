"""Generic estimation and exposure projection; callers supply only permitted causal history."""

from __future__ import annotations

import numpy as np
import pandas as pd


def covariance(returns, *, periods_per_year, shrinkage=True):
    if periods_per_year <= 0 or not np.isfinite(periods_per_year):
        raise ValueError("positive annualization factor required")
    frame = pd.DataFrame(returns).replace([np.inf, -np.inf], np.nan).dropna()
    if len(frame) < 2:
        raise ValueError("at least two complete causal return observations required")
    if shrinkage:
        from sklearn.covariance import LedoitWolf

        values = LedoitWolf().fit(frame.to_numpy()).covariance_
    else:
        values = np.atleast_2d(np.cov(frame.to_numpy(), rowvar=False, ddof=1))
    return pd.DataFrame(values * periods_per_year, index=frame.columns, columns=frame.columns)


def neutralize(scores, loadings, *, intercept=True):
    """Cross-sectional least-squares projection on declared loadings; no fitted future panel."""
    scores = pd.Series(scores, dtype=float)
    factors = pd.DataFrame(loadings).reindex(scores.index)
    valid = np.isfinite(scores) & np.isfinite(factors).all(axis=1)
    result = pd.Series(np.nan, index=scores.index, dtype=float)
    x = factors.loc[valid].to_numpy()
    if intercept:
        x = np.column_stack([np.ones(len(x)), x])
    if len(x) <= x.shape[1]:
        return result
    y = scores.loc[valid].to_numpy()
    result.loc[valid] = y - x @ np.linalg.lstsq(x, y, rcond=None)[0]
    return result


def volatility_target(weights, annual_covariance, *, target, maximum_gross=1.0):
    """Scale a proposed book downward to its declared volatility and gross budgets."""
    if not np.isfinite(target) or target < 0 or not 0 <= maximum_gross <= 1:
        raise ValueError("invalid portfolio risk mandate")
    weights = pd.Series(weights, dtype=float)
    if target == 0:
        return weights * 0
    cov = pd.DataFrame(annual_covariance).reindex(index=weights.index, columns=weights.index)
    if not np.isfinite(weights).all() or not np.isfinite(cov.to_numpy()).all():
        raise ValueError("finite aligned weights and covariance required")
    variance = float(weights.to_numpy() @ cov.to_numpy() @ weights.to_numpy())
    if variance < -1e-12:
        raise ValueError("negative portfolio variance")
    vol = np.sqrt(max(0.0, variance))
    gross = float(weights.abs().sum())
    scale = min(1.0, target / vol if vol else 1.0, maximum_gross / gross if gross else 1.0)
    return weights * scale
