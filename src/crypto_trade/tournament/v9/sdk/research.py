"""Causal training, generic features and portfolio facilities. No strategy recipe is supplied."""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np
import pandas as pd

from .api import Book, BookLimits, Position
from .helpers import make_valid
from .validate import validate_book


@dataclass(frozen=True)
class AccountPosition:
    symbol: str
    quantity: float
    weight: float
    stop_price: float
    pending: float = 0.0


@dataclass(frozen=True)
class AccountView:
    asof: pd.Timestamp
    equity: float
    cash: float
    high_water: float
    maximum_drawdown: float
    halted: bool
    positions: tuple[AccountPosition, ...] = ()

    @classmethod
    def from_dict(cls, data):
        expected = {
            "asof",
            "equity",
            "cash",
            "high_water",
            "maximum_drawdown",
            "halted",
            "positions",
        }
        if set(data) != expected:
            raise ValueError("invalid account snapshot")
        when = pd.Timestamp(data["asof"])
        if when.tzinfo is None or type(data["halted"]) is not bool:
            raise ValueError("invalid account time or halt state")
        values = [data[key] for key in ("equity", "cash", "high_water", "maximum_drawdown")]
        if not all(type(value) in (int, float) and np.isfinite(value) for value in values):
            raise ValueError("invalid account values")
        positions = tuple(AccountPosition(**row) for row in data["positions"])
        if any(
            not all(
                np.isfinite(getattr(p, key))
                for key in ("quantity", "weight", "stop_price", "pending")
            )
            for p in positions
        ):
            raise ValueError("invalid account positions")
        return cls(when, *values, data["halted"], positions)


@dataclass(frozen=True)
class Feature:
    name: str
    kind: str
    hours: int
    field: str = "close"

    def __post_init__(self):
        if not self.name or self.kind not in ("return", "volatility", "mean", "last", "zscore"):
            raise ValueError("unknown or unnamed feature")
        if type(self.hours) is not int or not 2 <= self.hours <= 52 * 7 * 24:
            raise ValueError("feature history must be 2 hours through 52 weeks")

    def compute(self, frame):
        frame = frame.tail(self.hours)
        if self.kind == "return":
            return frame.iloc[-1] / frame.iloc[0] - 1
        if self.kind == "volatility":
            return np.log(frame.where(frame > 0)).diff().std(ddof=1) * np.sqrt(24 * 365)
        if self.kind == "mean":
            return frame.mean()
        if self.kind == "last":
            return frame.iloc[-1]
        return (frame.iloc[-1] - frame.mean()) / frame.std(ddof=1).replace(0, np.nan)


class FeatureSet:
    def __init__(self, features):
        self.features = tuple(features)
        if not self.features or len({f.name for f in self.features}) != len(self.features):
            raise ValueError("nonempty, uniquely named features required")

    def transform(self, ctx):
        frames = {}
        for feature in self.features:
            frames.setdefault(
                feature.field, max(f.hours for f in self.features if f.field == feature.field)
            )
        data = {field: ctx.bars(field, hours=hours) for field, hours in frames.items()}
        return pd.DataFrame({f.name: f.compute(data[f.field]) for f in self.features})


class TrainingContext:
    """A host-scoped training view. All returned labels have passed purge and embargo checks."""

    def __init__(self, fetch, metadata):
        self._fetch = fetch
        self.metadata = dict(metadata)

    def bars(self, field, *, hours, symbols=None):
        return self._fetch("training_bars", {"field": field, "hours": hours, "symbols": symbols})

    def labels(self):
        return self._fetch("training_labels", {})

    def design_matrix(self, features: FeatureSet):
        labels = self.labels()
        if labels.empty:
            raise ValueError("no eligible training outcomes")
        field_hours = {}
        for feature in features.features:
            field_hours[feature.field] = int(self.metadata["history_hours"])
        symbols = list(dict.fromkeys(labels["symbol"]))
        frames = {}
        for field, hours in field_hours.items():
            width = max(1, 2_000_000 // hours)
            chunks = [
                self.bars(field, hours=hours, symbols=symbols[i : i + width])
                for i in range(0, len(symbols), width)
            ]
            frames[field] = pd.concat(chunks, axis=1)
        output, targets, keys = [], [], []
        for when, group in labels.groupby("start", sort=True):
            columns = {}
            for feature in features.features:
                history = frames[feature.field].loc[lambda f: f.index < when]
                columns[feature.name] = feature.compute(history)
            matrix = pd.DataFrame(columns).reindex(group["symbol"])
            output.extend(matrix.to_numpy())
            targets.extend(group["target"].to_numpy())
            keys.extend((when, symbol) for symbol in group["symbol"])
        index = pd.MultiIndex.from_tuples(keys, names=["time", "symbol"])
        return pd.DataFrame(
            output, index=index, columns=[f.name for f in features.features]
        ), pd.Series(targets, index=index)


def portfolio(
    scores,
    universe,
    *,
    gross=1.0,
    n=20,
    stops=0.10,
    limits=BookLimits(),
    account=None,
    no_trade_band=0.0,
    partial_rebalance=1.0,
):
    """Constrained target sizing. Reduced allocations remain reduced; empty inputs hold cash."""
    if not np.isfinite(gross) or not 0 <= gross <= limits.gross:
        raise ValueError("gross outside the trading mandate")
    if type(n) is not int or not 0 <= n <= limits.max_positions:
        raise ValueError("position count outside the mandate")
    if not 0 <= no_trade_band <= 1 or not 0 <= partial_rebalance <= 1:
        raise ValueError("invalid retention or rebalance fraction")
    if account is not None and account.halted:
        return Book(())
    scores = pd.Series(scores, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()
    allowed = {getattr(member, "symbol", member) for member in universe}
    scores = scores.loc[[symbol for symbol in scores.index if symbol in allowed]]
    scores = scores[scores != 0]
    n = min(n, len(scores))
    if gross == 0 or not n:
        return Book(())
    target = make_valid(
        scores,
        universe,
        n=n,
        stops=stops,
        limits=replace(limits, gross=min(gross, n * limits.max_abs_weight)),
    )
    if account is None or (not no_trade_band and partial_rebalance == 1):
        return target
    current = {p.symbol: p.weight for p in account.positions}
    desired = {p.symbol: p for p in target.positions}
    positions = []
    for symbol in sorted(set(current) | set(desired)):
        if symbol not in allowed:
            continue
        old = current.get(symbol, 0.0)
        new = desired[symbol].weight if symbol in desired else 0.0
        weight = old if abs(new - old) <= no_trade_band else old + partial_rebalance * (new - old)
        weight = float(np.clip(weight, -limits.max_abs_weight, limits.max_abs_weight))
        if abs(weight) > 1e-12:
            stop = (
                desired[symbol].stop
                if symbol in desired
                else float(stops[symbol] if hasattr(stops, "keys") else stops)
            )
            positions.append(Position(symbol, weight, stop))
    # Retention can retain old names. Trim and scale only downward to preserve feasibility.
    positions = sorted(positions, key=lambda p: (-abs(p.weight), p.symbol))[: limits.max_positions]
    total = sum(abs(p.weight) for p in positions)
    scale = min(1.0, gross / total) if total else 1.0
    return validate_book(
        Book(tuple(replace(p, weight=p.weight * scale) for p in positions)), universe, limits
    )


class PipelineStrategy:
    """Generic sklearn-compatible learning pipeline with host-controlled fitting and sizing."""

    def __init__(
        self,
        features,
        model,
        *,
        gross=1.0,
        n=20,
        stops=0.10,
        no_trade_band=0.0,
        partial_rebalance=1.0,
    ):
        self.features, self.model = features, model
        self.options = dict(
            gross=gross,
            n=n,
            stops=stops,
            no_trade_band=no_trade_band,
            partial_rebalance=partial_rebalance,
        )
        self.fitted = False

    def fit(self, ctx: TrainingContext):
        from sklearn.impute import SimpleImputer
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler

        x, y = ctx.design_matrix(self.features)
        good = y.notna() & np.isfinite(y)
        # Every learned transform is fitted here, within the same host-controlled training view.
        parameters = self.model.get_params() if hasattr(self.model, "get_params") else {}
        controls = {name: 1 for name in ("n_jobs", "nthread", "num_threads") if name in parameters}
        if "random_state" in parameters and parameters["random_state"] is None:
            controls["random_state"] = 7
        if controls:
            self.model.set_params(**controls)
        self.estimator = make_pipeline(
            SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler(), self.model
        )
        self.estimator.fit(x.loc[good], y.loc[good])
        self.fitted = True

    def decide(self, ctx):
        if not self.fitted:
            raise ValueError("host fitting has not completed")
        x = self.features.transform(ctx)
        scores = pd.Series(self.estimator.predict(x), index=x.index)
        return portfolio(
            scores, ctx.universe, limits=ctx.limits, account=ctx.account, **self.options
        )
