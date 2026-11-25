"""Fixture strategy (Task 16, R-WORKER-MEMORY): imports every library a strategy may use.

numpy, pandas, scipy, scikit-learn, statsmodels and LightGBM are imported when the file loads,
and each decision trains a small single-threaded LightGBM model and fits a ridge regression
before returning an equal-weight book. Under the policy's memory cap every week must be valid.
"""

from __future__ import annotations

import lightgbm
import numpy as np
import pandas as pd
import scipy.linalg
import sklearn.linear_model
import statsmodels.api
import t8sdk


class Heavy:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        rng = ctx.rng()
        features = rng.normal(size=(5000, 8))
        target = features[:, 0] + 0.1 * rng.normal(size=5000)
        params = {"verbose": -1, "num_threads": 1, "deterministic": True, "seed": 1}
        lightgbm.train(params, lightgbm.Dataset(features, target), num_boost_round=10)
        sklearn.linear_model.Ridge().fit(features, target)
        statsmodels.api.OLS(target, statsmodels.api.add_constant(features)).fit()
        scipy.linalg.inv(np.eye(8) + features[:8].T @ features[:8])
        pd.DataFrame(features).rolling(20).mean()
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t8sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def build_strategy() -> Heavy:
    return Heavy()
