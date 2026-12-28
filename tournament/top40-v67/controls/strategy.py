"""V67's comparison books: references without AI, and random books. They can never win.

Not tuned: 28 and 90 days of price, 14 days of funding, 12 coins per side. Only the sizes below were
fitted, on 2021 and 2022 without looking at returns: about 10% yearly volatility for each book, and
random books that trade as much as V63's teams did (8.6 times a year, 35% invested).
"""

import zlib

import numpy as np
import pandas as pd
from booksdk import (
    Book,
    Position,
    dual_window_vol,
    enforce_exposure_limits,
    funding_annualised,
    stop_from_vol,
)

PER_SIDE = 12
# Forecast volatility that gives about 10% in practice; stops leave long/short books unbalanced.
TARGET = {
    "long": 0.12,
    "short": 0.12,
    "momentum": 0.07,
    "trend": 0.15,
    "carry": 0.07,
    "mix": 0.09,
    "random": 0.06,
}
# A random coin's score is redrawn every REDRAW weeks.
REDRAW = 4


def _sides(score, volatility):
    """Long the best PER_SIDE coins, short the worst, equal risk per coin, 50% on each side."""

    ranked = score.dropna().sort_values().index
    if len(ranked) < 2 * PER_SIDE:
        return pd.Series(dtype=float)
    short, long = ranked[:PER_SIDE], ranked[-PER_SIDE:]
    size = 1 / volatility
    return pd.concat([size[long] / size[long].sum(), -size[short] / size[short].sum()]) / 2


def _trend(close, volatility):
    """Each coin follows its own 90-day direction, at equal risk per coin."""

    direction = np.sign(close.iloc[-1] / close.iloc[0] - 1).dropna()
    size = direction / volatility[direction.index]
    return size / size.abs().sum()


def _random(coins, week, seed):
    def score(coin):
        name = zlib.crc32(coin.encode())
        return np.random.default_rng([seed, name, (week + name) // REDRAW]).normal()

    return pd.Series({coin: score(coin) for coin in coins})


def _unit(name, seed, ctx, close, volatility):
    """The book's weights before sizing."""

    coins = list(close.columns)
    if name in ("long", "short"):
        return pd.Series((1 if name == "long" else -1) / len(coins), index=coins)
    if name == "momentum":
        recent = close.tail(28 * 24)
        return _sides(recent.iloc[-1] / recent.iloc[0] - 1, volatility)
    if name == "trend":
        return _trend(close, volatility)
    if name == "carry":
        paid = funding_annualised(ctx.funding(days=14, symbols=coins), days=14)
        return _sides(-paid.reindex(coins), volatility)
    if name == "mix":
        parts = [
            _unit(part, seed, ctx, close, volatility) for part in ("momentum", "trend", "carry")
        ]
        return pd.concat(parts, axis=1).fillna(0.0).mean(axis=1)
    if name == "random":
        week = int(ctx.decision_time.timestamp()) // (7 * 24 * 3600)
        return _sides(_random(coins, week, seed), volatility)
    raise ValueError(f"unknown control book {name!r}")


def build_strategy(configuration):
    name, seed = configuration["book"], int(configuration.get("seed", 0))

    class Control:
        def decide(self, ctx):
            if name == "cash" or ctx.account.halted:
                return Book(())
            coins = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=90 * 24, symbols=coins)
            close = close.loc[:, close.tail(28 * 24).notna().all()]
            returns = np.log(close).diff()
            daily = returns.tail(28 * 24).std() * 24**0.5
            close, daily = close.loc[:, daily > 0], daily[daily > 0]
            unit = _unit(name, seed, ctx, close, daily)
            if unit.empty:
                return Book(())
            weights = unit * min(1.0, TARGET[name] / dual_window_vol(returns, unit))
            if name not in ("long", "short"):
                weights = enforce_exposure_limits(weights, ctx.limits)
            stops = stop_from_vol(daily, 3.0, limits=ctx.limits)
            return Book(
                tuple(Position(c, float(w), float(stops[c])) for c, w in sorted(weights.items()))
            )

    return Control()
