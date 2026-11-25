"""Fixture strategy (Task 16): the stateless strategy, plus noise on every output channel.

It prints, writes to ``sys.stdout``, ``sys.__stdout__`` and file descriptor 1 directly -- once
with bytes shaped like a protocol frame -- and writes to stderr. The worker routes all of it to
stderr, so the book stream must be exactly the stateless fixture's.
"""

from __future__ import annotations

import os
import sys

import numpy as np
import pandas as pd
import t9sdk

HOURS = 24 * 14
NAMES = 12
OI_LAG = pd.Timedelta(hours=1, minutes=10)
FAKE_FRAME = b'\x00\x00\x00\x0dJ{"op":"bye"}'  # a well-formed frame


class Noisy:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        print(f"deciding {ctx.decision_time}")
        sys.stdout.write("x" * 70_000 + "\n")  # more than a pipe buffer
        sys.stdout.flush()
        sys.__stdout__.write("via sys.__stdout__\n")
        sys.__stdout__.flush()
        os.write(1, FAKE_FRAME)
        print("to stderr", file=sys.stderr)

        t0 = ctx.decision_time
        symbols = [member.symbol for member in ctx.universe]
        close = ctx.bars("close", hours=HOURS)
        volume = ctx.bars("quote_volume", hours=HOURS, symbols=symbols)
        funding = ctx.funding(days=7)
        oi = ctx.open_interest("oi_value", hours=72)
        btc = ctx.benchmark("BTC", "close", hours=HOURS)
        history = ctx.membership_history(weeks=4)
        notices = ctx.notices()
        print(close.tail(3))

        _before(t0, close.index, volume.index, btc.index)
        _before(t0, funding["funding_time"], notices["announced_at"], oi.index + OI_LAG)
        if len(history) and not bool((history["week"] <= t0).all()):
            raise AssertionError(f"membership of a week after {t0}")

        returns = t9sdk.log_returns(close)
        momentum = returns.sum(min_count=24)
        btc_move = float(np.log(btc.iloc[-1] / btc.iloc[0])) if len(btc) > 1 else 0.0
        carry = t9sdk.funding_annualised(funding, days=7).reindex(symbols).fillna(0.0)
        if len(oi) > 1:
            oi_change = np.log(oi.iloc[-1] / oi.iloc[0]).reindex(symbols).fillna(0.0)
        else:
            oi_change = pd.Series(0.0, index=symbols)
        persistence = history.groupby("symbol")["week"].count().reindex(symbols).fillna(0.0)
        liquidity = np.log1p(volume.sum(min_count=1)).fillna(0.0)

        score = (
            momentum
            - 0.1 * btc_move
            - 0.01 * carry
            + 0.001 * oi_change
            + 0.0001 * persistence
            + 1e-6 * liquidity
        )
        noticed = set(notices["symbol"].tolist())
        score = score[[symbol not in noticed for symbol in score.index]]
        daily_vol = returns.std() * np.sqrt(24.0)
        stops = t9sdk.stop_from_vol(daily_vol.reindex(score.index), 2.5).fillna(0.1)
        book = t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)
        print(book)
        return book


def _before(t0: pd.Timestamp, *columns: object) -> None:
    for column in columns:
        stamps = pd.DatetimeIndex(column)
        if len(stamps) and not bool((stamps < t0).all()):
            raise AssertionError(f"served a row at or after the decision time {t0}")


def build_strategy() -> Noisy:
    print("building")
    return Noisy()
