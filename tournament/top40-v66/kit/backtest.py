#!/usr/bin/env python3
"""Replay a strategy on the visible years with the rules the official engine uses.

    /work/kit/py /work/kit/backtest.py /work/lane  # all years, 15 s
    /work/kit/py /work/kit/backtest.py /work/lane --start 2022 --end 2023
    /work/kit/py /work/kit/backtest.py /work/lane --no-funding  # as in one of the hidden tests

From a research script (keep the tape, loading it takes a few seconds):

    import sys; sys.path.insert(0, "/work/kit")
    from backtest import Tape, simulate, summary
    tape = Tape()
    result = simulate(tape, build_strategy, {"lookback": 672})
    print(summary(result))          # result["daily"] holds the daily returns

Costs are the official doubled ones. Three details differ from the engine: volume limits apply to
new positions only, an announced delisting is sold at the next hour's open, and minute prices are
not used. Expect small differences; the official replay after each round is what counts.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

KIT = Path(__file__).resolve().parent
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

from t14data import BAR_FIELDS, TrainingData  # noqa: E402
from t62sdk import (  # noqa: E402
    AccountPosition,
    AccountView,
    Book,
    BookLimits,
    Member,
    validate_book,
)
from t62sdk.rpc import week_rng  # noqa: E402

RULES = json.loads((KIT / "docs/RULES.json").read_text())
HOUR, WEEK = pd.Timedelta(hours=1), pd.Timedelta(weeks=1)


class Tape:
    """The visible market, loaded once."""

    def __init__(self, root=None):
        data = TrainingData(root)
        self.hours = data.hours.as_unit("ns")
        self.symbols = tuple(data.symbols)
        self.column = {symbol: i for i, symbol in enumerate(self.symbols)}
        self.bars = {
            field: np.load(data.root / "bars" / f"{field}.npy", mmap_mode="r")
            for field in BAR_FIELDS
        }
        self.funding = data.funding().sort_values("funding_time", kind="stable")
        self.funding_ns = self._ns(self.funding["funding_time"])
        # each event as (hour, column, rate, mark): what a position held in that hour pays
        self.paid_hour = (self.funding_ns - self.hours[0].value) // HOUR.value
        self.paid_column = self.funding["symbol"].map(self.column).to_numpy()
        self.paid_rate = self.funding["rate"].to_numpy(float)
        self.paid_mark = self.funding["mark_price"].to_numpy(float)
        self.members = data.membership()
        self.members_ns = self._ns(self.members["week"])
        self.notices = data.notices()
        self.notices_ns = self._ns(self.notices["announced_at"])
        exits = pd.read_parquet(data.root / "exits.parquet")
        self.exits = {
            self.column[symbol]: int((when - self.hours[0].value) // HOUR.value) + 1
            for symbol, when in zip(exits["symbol"], self._ns(exits["exit_time"]))
            if symbol in self.column
        }

    def remove_funding(self):
        """The same market if nobody paid funding, as in one of the hidden tests."""

        self.funding, self.funding_ns = self.funding.iloc[:0], self.funding_ns[:0]
        self.paid_hour = self.paid_hour[:0]

    @staticmethod
    def _ns(times) -> np.ndarray:
        # Stored times are microseconds and Timestamp.value is nanoseconds: never compare them raw.
        return pd.DatetimeIndex(times).as_unit("ns").asi8

    def universe(self, when: pd.Timestamp) -> tuple[Member, ...]:
        rows = self.members[self.members_ns == when.value].sort_values("rank")
        return tuple(
            Member(str(r.symbol), int(r.rank), float(r.median_quote_volume))
            for r in rows.itertuples()
        )


class Context:
    """What a strategy sees at one decision: nothing at or after ``decision_time``."""

    def __init__(self, tape, when, limits, previous, account):
        self._tape, self.decision_time, self.limits = tape, when, limits
        self.previous_book, self.account = previous, account
        self.universe = tape.universe(when)
        self._index = int((when - tape.hours[0]) / HOUR)

    def rng(self):
        return week_rng(int(RULES["execution"].get("seed", 0)), self.universe)

    def _names(self, symbols):
        if symbols is None:
            return [member.symbol for member in self.universe]
        tape, now = self._tape, self.decision_time.value
        known = set(tape.members["symbol"][tape.members_ns <= now])
        known |= set(tape.notices["symbol"][tape.notices_ns < now]) | {"BTCUSDT", "ETHUSDT"}
        if unknown := sorted(set(symbols) - known):
            raise ValueError(f"never in the universe up to this week: {unknown[:5]}")
        return list(symbols)

    def bars(self, field, *, hours, symbols=None):
        if not 1 <= hours <= RULES["execution"]["maximum_lookback_hours"]:
            raise ValueError("hours is outside the lookback limit")
        names = self._names(symbols)
        first = self._index - hours
        rows = self._tape.bars[field][max(0, first) : self._index]
        values = np.full((hours, len(names)), np.nan)
        values[hours - len(rows) :] = rows[:, [self._tape.column[name] for name in names]]
        times = pd.date_range(end=self.decision_time - HOUR, periods=hours, freq="h")
        return pd.DataFrame(values, times, names)

    def benchmark(self, role, field, *, hours):
        symbol = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}[role]
        return self.bars(field, hours=hours, symbols=[symbol])[symbol].rename(role)

    def funding(self, *, days, symbols=None):
        names, now = self._names(symbols), self.decision_time
        first, last = np.searchsorted(
            self._tape.funding_ns, [(now - pd.Timedelta(days=days)).value, now.value]
        )
        rows = self._tape.funding.iloc[first:last]
        columns = ["funding_time", "symbol", "rate", "mark_price", "interval_hours"]
        return rows.loc[rows["symbol"].isin(names), columns].reset_index(drop=True)

    def membership_history(self, *, weeks):
        first = (self.decision_time - (weeks - 1) * WEEK).value
        times = self._tape.members_ns
        inside = (times >= first) & (times <= self.decision_time.value)
        return self._tape.members[inside].reset_index(drop=True)

    def notices(self):
        times, now = self._tape.notices_ns, self.decision_time
        inside = (times >= (now - 104 * WEEK).value) & (times < now.value)
        columns = ["notice_id", "symbol", "kind", "announced_at", "settlement_at"]
        return self._tape.notices.loc[inside, columns].reset_index(drop=True)


class _Portfolio:
    def __init__(self, tape):
        self.tape, self.n = tape, len(tape.symbols)
        config = RULES["execution"]
        self.cash = self.equity = self.high = float(config["initial_equity"])
        self.quantity, self.stop = np.zeros(self.n), np.zeros(self.n)
        self.last = np.zeros(self.n)
        self.drawdown, self.halted = 0.0, False
        double = config["cost_multiplier"] / 1e4
        self.cost = (config["fee_bps"] + config["slippage_bps"]) * double
        self.stop_cost = self.cost + config["stop_extra_bps"] * double
        self.exit_cost = self.cost + config["delisting_extra_bps"] * double
        self.turnover = self.paid = 0.0
        self.stops = 0

    def view(self, when) -> AccountView:
        held = np.flatnonzero(self.quantity)
        positions = tuple(
            AccountPosition(
                self.tape.symbols[i],
                float(self.quantity[i]),
                float(self.quantity[i] * self.last[i] / self.equity),
                float(self.stop[i]),
            )
            for i in held
        )
        return AccountView(
            when, self.equity, self.cash, self.high, self.drawdown, self.halted, positions
        )

    def _trade(self, i, quantity, price, rate):
        notional = abs(quantity) * price
        self.cash -= quantity * price + notional * rate
        self.quantity[i] += quantity
        self.turnover += notional / 2 / self.equity
        self.paid += notional * rate / self.equity

    def rebalance(self, k: int, book: Book):
        """Trade to the book's weights at hour ``k``'s open."""

        bars, config = self.tape.bars, RULES["execution"]
        opened = np.array(bars["open"][k], float)
        self.last = np.where(np.isfinite(opened), opened, self.last)
        self._pay_funding(k)
        equity = self.cash + self.quantity @ self.last
        target = np.zeros(self.n)
        for position in book.positions:
            i = self.tape.column[position.symbol]
            if np.isfinite(opened[i]):
                target[i] = position.weight * equity / opened[i]
        volume = np.nansum(
            bars["quote_volume"][k - config["participation_lookback_hours"] : k], axis=0
        )
        order = target - self.quantity
        for i in np.flatnonzero(order):
            if self.last[i] <= 0:
                continue
            size = order[i]
            if abs(target[i]) > abs(self.quantity[i]) or target[i] * self.quantity[i] < 0:
                most = config["participation"] * volume[i] / self.last[i]
                size = float(np.clip(size, -most, most))
            self._trade(i, size, self.last[i], self.cost)
        self.stop[:] = 0.0
        for position in book.positions:
            i = self.tape.column[position.symbol]
            self.stop[i] = opened[i] * (1 - np.sign(position.weight) * position.stop)

    def _pay_funding(self, k: int):
        first, last = np.searchsorted(self.tape.paid_hour, [k, k + 1])
        for event in range(first, last):
            i = self.tape.paid_column[event]
            if np.isfinite(i) and self.quantity[int(i)]:
                i, mark = int(i), self.tape.paid_mark[event]
                mark = mark if np.isfinite(mark) else self.last[i]
                self.cash -= self.quantity[i] * mark * self.tape.paid_rate[event]

    def hour(self, k: int, prices, *, funded: bool):
        """Funding, delisting exits, stops, then the mark at hour ``k``'s close."""

        if not funded:
            self._pay_funding(k)
        opened, high, low, close = prices
        for i in np.flatnonzero(self.quantity):
            quantity = self.quantity[i]
            if self.halted or self.tape.exits.get(i, -1) == k:
                price = opened[i] if np.isfinite(opened[i]) else self.last[i]
                self._trade(i, -quantity, price, self.cost if self.halted else self.exit_cost)
                continue
            stop = self.stop[i]
            if stop > 0 and (low[i] <= stop if quantity > 0 else high[i] >= stop):
                worst = min(opened[i], stop) if quantity > 0 else max(opened[i], stop)
                self._trade(i, -quantity, worst, self.stop_cost)
                self.stops += 1
        self.last = np.where(np.isfinite(close), close, self.last)
        self.equity = max(self.cash + float(self.quantity @ self.last), 1e-9)
        self.high = max(self.high, self.equity)
        self.drawdown = max(self.drawdown, 1 - self.equity / self.high)
        self.halted = self.halted or bool(self.drawdown >= RULES["safety"]["maximum_drawdown"])


def simulate(tape: Tape, build_strategy, configuration: dict, *, start=None, end=None) -> dict:
    """Replay from a fresh account. ``start`` and ``end`` are Mondays; the end is not included."""

    period = RULES["visible"]
    start, end = (
        pd.to_datetime(value if value is not None else default, utc=True)
        for value, default in ((start, period["start"]), (end, period["end"]))
    )
    strategy = build_strategy(copy.deepcopy(configuration))
    limits = BookLimits(**RULES["execution"]["book_limits"])
    account = _Portfolio(tape)
    first, last = (int((when - tape.hours[0]) / HOUR) for when in (start, end))
    delay = RULES["execution"]["execution_delay_hours"]
    account.last = np.nan_to_num(np.array(tape.bars["close"][first - 1], float))
    equity = np.empty(last - first)
    previous, due, broken, errors, books = None, {}, set(), [], []
    fields = [tape.bars[name] for name in ("open", "high", "low", "close")]
    for k in range(first, last):
        if (k - first) % 168 == 0:
            when = tape.hours[k]
            prices = [np.array(bars[k : k + 168], float) for bars in fields]
            context = Context(tape, when, limits, previous, account.view(when))
            try:
                book = strategy.decide(context)
                validate_book(book, [m.symbol for m in context.universe], limits)
                previous = book
            except Exception as error:  # an invalid week ends trading, as in the official replay
                errors.append(f"{when.date()}: {type(error).__name__}: {error}")
                book = Book(())
                broken.add(k + delay)
            due[k + delay] = book
            books.append([p.weight for p in book.positions])
        rebalanced = k in due and not account.halted
        if rebalanced:
            account.rebalance(k, due[k])
            account.halted = k in broken
        row = (k - first) % 168
        account.hour(k, [p[row] for p in prices], funded=rebalanced)
        equity[k - first] = account.equity
    closes = np.r_[RULES["execution"]["initial_equity"], equity[23::24]]
    days = pd.date_range(start, end, freq="D", inclusive="left")
    years = len(days) / 365
    return dict(
        daily=pd.Series(closes[1:] / closes[:-1] - 1, days),
        drawdown=account.drawdown,
        halted=account.halted,
        turnover=account.turnover / years,
        costs=account.paid / years,
        stops=account.stops,
        errors=errors,
        books=books,
    )


def sharpe(daily) -> float:
    daily = np.asarray(daily, float)
    spread = daily.std(ddof=1)
    return float(daily.mean() / spread * 365**0.5) if spread > 1e-12 else 0.0


COMMON = pd.read_csv(KIT / "docs/common.csv", index_col=0, parse_dates=True)


def unique(daily) -> float:
    """The Sharpe ratio of what the shared bet and the average of the 40 coins do not explain."""

    common = COMMON.reindex(daily.index).to_numpy(float)
    own = daily.to_numpy(float) - daily.mean()
    slopes = np.linalg.lstsq(common - common.mean(axis=0), own, rcond=None)[0]
    return sharpe(daily.to_numpy(float) - common @ slopes)


def summary(result: dict) -> dict:
    """The numbers the official feedback reports, from a local replay."""

    daily = result["daily"]
    kinds = pd.Series(RULES["quarters"]).rename(lambda day: pd.Timestamp(day, tz="UTC"))
    condition = kinds.reindex(daily.index, method="ffill")
    weights = [np.array(book) for book in result["books"] if len(book)]
    gross = [np.abs(book).sum() for book in weights]
    return dict(
        sharpe=round(sharpe(daily), 2),
        unique_sharpe=round(unique(daily), 2),
        by_condition={
            kind: dict(sharpe=round(sharpe(part), 2), total=round(float((1 + part).prod() - 1), 4))
            for kind, part in daily.groupby(condition)
        },
        volatility=round(float(daily.std() * 365**0.5), 4),
        drawdown=round(result["drawdown"], 4),
        halted=result["halted"],
        turnover=round(result["turnover"], 1),
        costs=round(result["costs"], 4),
        largest_coin=round(
            max((np.abs(b).max() / g for b, g in zip(weights, gross)), default=0), 3
        ),
        net_to_gross=round(max((abs(b.sum()) / g for b, g in zip(weights, gross)), default=0), 3),
        breadth=round(
            float(np.mean([g**2 / (b**2).sum() for b, g in zip(weights, gross)] or [0])), 1
        ),
        stops=result["stops"],
        invalid_weeks=len(result["errors"]),
        errors=result["errors"][:5],
    )


def load(lane: Path):
    """``build_strategy`` and the configuration of a lane."""

    names: dict = {"__name__": "strategy"}
    path = lane / "strategy.py"
    exec(compile(path.read_text(), str(path), "exec"), names)
    return names["build_strategy"], json.loads((lane / "configuration.json").read_text())


def _monday(year: str | None):
    if year is None:
        return None
    day = pd.Timestamp(f"{year}-01-01" if len(year) == 4 else year, tz="UTC")
    return day + pd.Timedelta(days=(7 - day.weekday()) % 7)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("lane", type=Path)
    parser.add_argument("--start", help="a year or a date; the next Monday is used")
    parser.add_argument("--end")
    parser.add_argument("--no-funding", action="store_true")
    options = parser.parse_args()
    build, configuration = load(options.lane)
    tape = Tape()
    if options.no_funding:
        tape.remove_funding()
    result = simulate(
        tape, build, configuration, start=_monday(options.start), end=_monday(options.end)
    )
    print(json.dumps(summary(result), indent=1))


if __name__ == "__main__":
    main()
