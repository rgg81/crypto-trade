"""The Top-40 V9 event engine: weekly books traded on 1h bars (spec §4; plan Task 13).

One engine runs the team kit, the official IS evaluation, the sealed holdout, catch-up and the
forward paper desks. A book is a set of signed weights, each with a stop distance. It is placed at
its decision hour's open and then left alone: a position leaves mid-week only by its stop, a
delisting or a termination, and the freed cash waits for the next book.

Each hour k (h = market.hours[k]) runs these steps, in this order:

1. Funding: each funding event of hour k on a held symbol charges ``cash -= q * mark * rate``.
   Then a delisting close deferred to this open (a delisting with no 1m price, rule 3a) fills at
   the open, as ``delisting_1h``: it is an order placed for this open, so it precedes the
   rebalance and every stop of the hour.
2. Rebalance, when a book is due at h (``rebalance``). Reductions come first, then increases,
   scaled so the post-trade gross stays within equity. An untraded reduction goes pending; an
   untraded increase stays in cash. Every position in the new book takes the open as its entry and
   its stop from it.
3. For each held symbol, in name order (``step_hour``): (a) a delisting exit due this hour, (b) the
   stop, (c) a pending reduction, (d) a no-notice termination -- at the worst adverse traded price
   over the last 7 days of real bars the position was held (``held_since``, never re-based by a
   Monday that keeps it; ruling R-NO-NOTICE-WINDOW) --, (e) a settlement residual.
4. Mark: ``equity(h + 1h) = cash + sum(q * last traded close)``. Equity <= 0 is ruin: the book is
   wiped and equity stays 0.

Every change of cash or quantity goes through ``_fill`` (participation cap, costs, dust). The only
other writes to cash are funding, ruin and the flat start; a static test pins this.

Driving it: ``simulate`` runs a window. A forward desk drives the same transition hour by hour,
with one ``Recorder`` per engine state:

    for k in the hours to process:
        if a book is due at market.hours[k]:
            rebalance(state, book, market, k, m=m, config=config, out=recorder)
        step_hour(state, market, k, m=m, config=config, out=recorder)

This loop is exactly what ``simulate`` does. Between the two calls the recorder holds the open hour:
whether funding and the deferred closes were done, and how much of each symbol's participation is
spent. So the rules keep their order either way: ``rebalance`` charges the hour's funding before it
trades, and ``step_hour`` never charges it twice. While an hour is open the state is marked
(``hour_open``): it cannot be checkpointed and no other recorder can finish the hour.
"""

from __future__ import annotations

import copy
import dataclasses
import functools
import itertools
import math
from collections.abc import Mapping, Sequence
from typing import Literal

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.market import DelistingExit, MarketData, MinuteWindow, aware_utc
from crypto_trade.tournament.v9.policy import POLICY, Policy
from crypto_trade.tournament.v9.sdk.api import Book
from crypto_trade.tournament.v9.unobserved import UnobservedTradeDataError

FILL_REASONS = (
    "rebalance",
    "portfolio_stop",
    "operational_exit",
    "pending",
    "stop",
    "stop_gap",
    "delisting",
    "delisting_1h",
    "no_notice",
    "settlement_residual",
)
"""Why a fill happened. ``stop*`` fills pay the stop surcharge, ``delisting*`` the delisting one."""

EVENT_KINDS = (
    "portfolio_halt",
    "account_phase_reset",  # V62-A5: per-phase account risk-overlay restart (documented law)
    "decision_superseded",
    "invalid_week",  # a cash week: the book was invalid, failed or timed out
    "no_fill",  # an increase (or part of one) that could not be bought: it stays in cash
    "pending",  # a reduction (or part of one) that could not be sold: retried hourly
    "stop",  # a stop fired
    "delisting",  # a delisting exit: filled, or deferred to the next traded open
    "dust",  # float residue snapped to zero
    "ruin",  # equity <= 0: the book is wiped and stays at zero
    "SETTLEMENT_WITHOUT_NOTICE",  # incident: a contract stopped trading with no notice
    "DELIVERY_RESIDUAL_POSITION",  # incident: a position still open at its settlement
)
"""Every kind of row in ``SimResult.events``. Upper-case kinds are incidents."""

WEEK_STATUSES = ("valid", "invalid", "error", "timeout")
LOST_CAUSES = ("timeout", "memory", "death", "protocol", "start", "catch-up")
"""Why a week's worker was lost (R-WORKER-LOST, R-LOST-EXPLICIT): ``WeekBook.lost_cause``."""

FILL_COLUMNS = ("time", "symbol", "quantity", "price", "notional", "cost", "reason")
EVENT_COLUMNS = ("time", "symbol", "kind", "detail")
POSITION_COLUMNS = ("week", "symbol", "quantity", "stop_price", "entry_price", "weight_at_entry")
EXPOSURE_COLUMNS = ("time", "symbol", "weight")
FUNDING_COLUMNS = ("time", "symbol", "quantity", "mark", "rate", "amount")

# Closures the exchange imposes rather than trades the market can refuse: not participation-capped.
_FORCED = frozenset({"no_notice", "settlement_residual"})
# Ruling R-ENGINE-CONSTANTS: an engine constant, not a policy number (the brief's numerical slack on
# "post-trade gross <= equity"; a valid book's gross is 1 within 1e-9).
_GROSS_TOLERANCE = 1e-12
# Ruling R-ENGINE-CONSTANTS: an engine constant, not a policy number. V6's settle_forced_exits
# rule: a residual at settlement takes a 100% adverse haircut (longs at 0, shorts at 2x last close).
_SETTLEMENT_HAIRCUT = 1.0
_HOUR = pd.Timedelta(hours=1)
_STATE_VERSION = 4  # 2: holdings carry ``held_since`` (R-NO-NOTICE-WINDOW)
_TIME_COLUMNS = frozenset({"time", "week"})
_TEXT_COLUMNS = frozenset({"symbol", "reason", "kind", "detail"})


@dataclasses.dataclass(frozen=True)
class EngineConfig:
    """The engine's numbers. ``participation = math.inf`` disables the participation cap (ruling
    R-CAP-INF); with a finite participation and no prior volume the cap is 0 and nothing fills."""

    fee_bps: float
    slippage_bps: float
    stop_extra_bps: float
    delisting_extra_bps: float
    participation: float
    participation_lookback_hours: int
    dust_fraction: float
    initial_equity: float
    no_notice_lookback_days: int
    execution_delay_hours: int = 0
    # V62-A5 (V61 closeout F4.3): UTC ISO timestamps at which the ACCOUNT RISK OVERLAY restarts —
    # high-water anchored to the mark at the boundary, drawdown governor unhalted, governor exit
    # orders dropped. Strategy state (holdings, learned books) is NOT touched: the desk keeps its
    # book into the new phase, but a halt earned in one phase cannot zero the next. Empty tuple =
    # continuous account (every edition before V62). Serialized as ISO strings so the value rides
    # receipts (dataclasses.asdict -> JSON) and stress replays reproduce it exactly.
    account_reset_times: tuple = ()

    def __post_init__(self) -> None:
        if type(self.execution_delay_hours) is not int or self.execution_delay_hours < 0:
            raise ValueError("execution_delay_hours must be a nonnegative integer")
        resets = []
        for value in self.account_reset_times:
            stamp = pd.Timestamp(value)
            if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
                raise ValueError(
                    f"EngineConfig.account_reset_times entries must be tz-aware UTC, got {value!r}"
                )
            resets.append(stamp.tz_convert("UTC") if hasattr(stamp, "tz_convert") else stamp)
        resets = tuple(t.isoformat() for t in resets)
        if any(a >= b for a, b in zip(resets, resets[1:])):
            raise ValueError("EngineConfig.account_reset_times must be strictly increasing")
        object.__setattr__(self, "account_reset_times", resets)
        for name in (
            "fee_bps",
            "slippage_bps",
            "stop_extra_bps",
            "delisting_extra_bps",
            "dust_fraction",
        ):
            value = getattr(self, name)
            if not (isinstance(value, int | float) and math.isfinite(value) and value >= 0):
                raise ValueError(f"EngineConfig.{name} must be finite and >= 0, got {value!r}")
        if not (isinstance(self.participation, int | float) and self.participation > 0):
            raise ValueError(f"EngineConfig.participation must be > 0, got {self.participation!r}")
        if not (math.isfinite(self.initial_equity) and self.initial_equity > 0):
            raise ValueError(
                f"EngineConfig.initial_equity must be > 0, got {self.initial_equity!r}"
            )
        for name in ("participation_lookback_hours", "no_notice_lookback_days"):
            value = getattr(self, name)
            if not (isinstance(value, int) and not isinstance(value, bool) and value >= 1):
                raise ValueError(f"EngineConfig.{name} must be an integer >= 1, got {value!r}")

    @classmethod
    def from_policy(cls, policy: Policy = POLICY) -> EngineConfig:
        costs = policy.costs
        return cls(
            fee_bps=costs.fee_bps,
            slippage_bps=costs.slippage_bps,
            stop_extra_bps=costs.stop_extra_bps,
            delisting_extra_bps=costs.delisting_extra_bps,
            participation=costs.participation,
            participation_lookback_hours=costs.participation_lookback_hours,
            dust_fraction=costs.dust_fraction,
            initial_equity=costs.initial_equity,
            no_notice_lookback_days=policy.lifecycle.no_notice_lookback_days,
            execution_delay_hours=policy.lifecycle.execution_delay_hours,
        )


@dataclasses.dataclass(frozen=True)
class WeekBook:
    """One decision: the book due at ``decision_time``, or why there is none.

    Only a ``valid`` week trades its book; any other status is a cash week. The engine does not
    validate books against the rules (the broker does), but a ``valid`` week must carry one.

    ``lost`` and ``lost_cause`` are the broker's explicit record of a week whose worker was lost --
    its ``decide()`` never returned -- and why (``LOST_CAUSES``; rulings R-WORKER-LOST and
    R-LOST-EXPLICIT). The broker writes it for every week it produces; a week whose ``decide()``
    returned is ``False`` (the default); ``None`` means the week carries no record (read from a
    stream frame written before it). Neither field enters the stream hash (``BookStream.sha256``):
    a lost week is a cash week like any other. A ``timeout`` week's ``decide()`` never returned,
    so it is lost: ``lost=False`` on one is refused (Task 34 polish; R-TIMEOUT-SKIP replays never
    call ``decide()`` for it).
    """

    decision_time: pd.Timestamp
    status: Literal["valid", "invalid", "error", "timeout"]
    book: Book | None
    detail: str = ""
    lost: bool | None = False
    lost_cause: str = ""
    execution_time: pd.Timestamp | None = None
    superseded: tuple[pd.Timestamp, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "decision_time", aware_utc(self.decision_time, "decision_time"))
        if self.execution_time is not None:
            when = aware_utc(self.execution_time, "execution_time")
            if when < self.decision_time or when != when.floor("h"):
                raise ValueError("execution_time must be an hour at or after the decision cutoff")
            object.__setattr__(self, "execution_time", when)
        if self.status not in WEEK_STATUSES:
            raise ValueError(f"unknown week status {self.status!r}; statuses: {WEEK_STATUSES}")
        if self.status == "valid" and not isinstance(self.book, Book):
            raise ValueError(f"the valid week at {self.decision_time} carries no Book")
        if not isinstance(self.detail, str):
            raise TypeError(f"WeekBook.detail must be a string, got {self.detail!r}")
        if self.lost is not None and not isinstance(self.lost, bool):
            raise TypeError(f"WeekBook.lost must be True, False or None, got {self.lost!r}")
        if self.lost:
            if self.status not in ("timeout", "error") or self.lost_cause not in LOST_CAUSES:
                raise ValueError(
                    f"the lost week at {self.decision_time} must be a timeout or error week with "
                    f"a cause in {LOST_CAUSES}, not {self.status!r}/{self.lost_cause!r}"
                )
        elif self.lost_cause:
            raise ValueError(f"the week at {self.decision_time} has a cause but is not lost")
        if self.status == "timeout" and self.lost is False:
            raise ValueError(
                f"the timeout week at {self.decision_time} is not marked lost: its decide() never "
                "returned, so the week is lost (lost=True, with its cause)"
            )


def execution_time(week: WeekBook, config: EngineConfig) -> pd.Timestamp:
    """Eligible hourly open. Runtime publication may delay, never advance, this open."""
    scheduled = week.decision_time + pd.Timedelta(hours=config.execution_delay_hours)
    return max(scheduled, week.execution_time) if week.execution_time is not None else scheduled


def due_books(books: Sequence[WeekBook], config: EngineConfig) -> dict[pd.Timestamp, WeekBook]:
    """One book per eligible open; simultaneous late publications execute only the latest cutoff."""
    found, cutoffs = {}, set()
    for week in sorted(books, key=lambda w: w.decision_time):
        if week.decision_time in cutoffs:
            raise ValueError(f"duplicate books for {week.decision_time}")
        cutoffs.add(week.decision_time)
        when = execution_time(week, config)
        if when in found:
            old = found[when]
            week = dataclasses.replace(
                week, superseded=(*old.superseded, old.decision_time, *week.superseded)
            )
        found[when] = week
    return found


@dataclasses.dataclass
class Holding:
    """One open position. ``side`` is the sign of ``quantity``; ``stop_price``, ``entry_price`` and
    ``entry_time`` come from the last book that held it on this side (each Monday that keeps it
    re-bases them: the stop reference is the Monday open). ``held_since`` is when this continuous
    holding on this side opened -- set when the position opens or flips side, never re-based --
    and starts rule 3d's no-notice window (ruling R-NO-NOTICE-WINDOW)."""

    quantity: float
    side: int
    stop_price: float
    entry_price: float
    entry_time: pd.Timestamp
    held_since: pd.Timestamp


@dataclasses.dataclass
class EngineState:
    """Everything the engine carries from one hour to the next. ``time`` is the start of the next
    hour to process. ``pending`` holds, per held symbol, the signed reduction still to execute.
    ``deferred`` names the held symbols whose delisting close waits for the next traded open (symbol
    to notice id). ``hour_open`` is set while an hour is being processed (between its first
    ``rebalance``/``step_hour`` call and the end of its ``step_hour``); it is never serialized, and
    a state with an open hour cannot be checkpointed."""

    time: pd.Timestamp
    cash: float
    holdings: dict[str, Holding]
    pending: dict[str, float]
    ruined: bool = False
    high_water: float = 0.0
    maximum_drawdown: float = 0.0
    halted: bool = False
    operational_halt: bool = False
    deferred: dict[str, str] = dataclasses.field(default_factory=dict)
    hour_open: bool = dataclasses.field(default=False, init=False, repr=False, compare=False)

    def to_json(self) -> dict:
        """A JSON-ready checkpoint. Floats travel as ``float.hex`` strings and come back exact.
        Refused in the middle of an hour: the hour's bookkeeping (funding charged, participation
        spent) lives in its recorder and would be lost."""

        if self.hour_open:
            raise RuntimeError(
                f"cannot checkpoint in the middle of the hour at {self.time}: finish it with "
                "step_hour first"
            )
        return {
            "version": _STATE_VERSION,
            "time": _iso(self.time),
            "cash": float(self.cash).hex(),
            "ruined": bool(self.ruined),
            "high_water": float(self.high_water).hex(),
            "maximum_drawdown": float(self.maximum_drawdown).hex(),
            "halted": self.halted,
            "operational_halt": self.operational_halt,
            "holdings": {
                symbol: {
                    "quantity": float(holding.quantity).hex(),
                    "side": int(holding.side),
                    "stop_price": float(holding.stop_price).hex(),
                    "entry_price": float(holding.entry_price).hex(),
                    "entry_time": _iso(holding.entry_time),
                    "held_since": _iso(holding.held_since),
                }
                for symbol, holding in sorted(self.holdings.items())
            },
            "pending": {symbol: float(q).hex() for symbol, q in sorted(self.pending.items())},
            "deferred": {symbol: notice for symbol, notice in sorted(self.deferred.items())},
        }

    @classmethod
    def from_json(cls, d: dict) -> EngineState:
        """The state ``to_json`` wrote. Refuses anything malformed or inconsistent."""

        if not isinstance(d, Mapping):
            raise TypeError(f"an engine state is a mapping, got {type(d).__name__}")
        if d.get("version") != _STATE_VERSION:
            raise ValueError(f"unknown engine state version {d.get('version')!r}")
        expected = {
            "version",
            "time",
            "cash",
            "ruined",
            "holdings",
            "pending",
            "deferred",
            "high_water",
            "maximum_drawdown",
            "halted",
            "operational_halt",
        }
        if set(d) != expected:
            raise ValueError(f"engine state keys {sorted(d)} are not {sorted(expected)}")
        if not isinstance(d["ruined"], bool):
            raise TypeError(f"ruined must be a bool, got {d['ruined']!r}")
        holdings = {}
        for symbol, raw in _mapping(d["holdings"], "holdings").items():
            raw = _mapping(raw, f"holding {symbol}")
            fields = {"quantity", "side", "stop_price", "entry_price", "entry_time", "held_since"}
            if set(raw) != fields:
                raise ValueError(f"holding {symbol} keys {sorted(raw)} are not {sorted(fields)}")
            side = raw["side"]
            if not isinstance(side, int) or isinstance(side, bool):
                raise TypeError(f"holding {symbol}: side must be an integer, got {side!r}")
            holdings[symbol] = Holding(
                quantity=_unhex(raw["quantity"]),
                side=side,
                stop_price=_unhex(raw["stop_price"]),
                entry_price=_unhex(raw["entry_price"]),
                entry_time=_parse_time(raw["entry_time"]),
                held_since=_parse_time(raw["held_since"]),
            )
        pending = {s: _unhex(v) for s, v in _mapping(d["pending"], "pending").items()}
        deferred = dict(_mapping(d["deferred"], "deferred"))
        state = cls(
            time=_parse_time(d["time"]),
            cash=_unhex(d["cash"]),
            holdings=holdings,
            pending=pending,
            ruined=d["ruined"],
            high_water=_unhex(d["high_water"]),
            maximum_drawdown=_unhex(d["maximum_drawdown"]),
            halted=d["halted"],
            operational_halt=d["operational_halt"],
            deferred=deferred,
        )
        _check_state(state)
        return state


@dataclasses.dataclass(frozen=True, eq=False)
class SimResult:
    """One engine run.

    ``hourly_equity`` is indexed by hour END (h + 1h); ``daily_returns`` by day start (UTC
    midnight), ``r_d = E(d + 1) / E(d) - 1``. ``fills``, ``events``, ``weekly_positions`` and
    ``funding`` have the ``*_COLUMNS`` columns; every cash change is a fill (with its cost) or a
    funding row.
    """

    hourly_equity: pd.Series
    daily_returns: pd.Series
    fills: pd.DataFrame
    events: pd.DataFrame
    weekly_positions: pd.DataFrame
    final_state: EngineState
    cost_multiplier: float
    funding: pd.DataFrame = dataclasses.field(default_factory=lambda: _frame([], FUNDING_COLUMNS))
    exposures: pd.DataFrame = dataclasses.field(
        default_factory=lambda: _frame([], EXPOSURE_COLUMNS)
    )

    execution_schedule: dict = dataclasses.field(default_factory=dict)


class _Hour:
    """The hour in progress, shared by its rebalance and its step. It records whether funding was
    charged and how much participation each symbol has spent. It also holds the hour's reference
    equity: computed once, before the hour's first trade, at its open prices after funding."""

    def __init__(
        self, state: EngineState, market: MarketData, k: int, config: EngineConfig, m: float
    ) -> None:
        self.state = state
        self.market = market
        self.k = k
        self.h: pd.Timestamp = market.hours[k]
        self.config = config
        self.m = m
        self.funded = False
        self.opened = False  # the deferred delisting closes of this open were executed
        self.at_open: set[str] = set()  # symbols whose deferred close was tried at this open
        self.rebalanced = False
        self.cap_used: dict[str, float] = {}
        self._caps: dict[str, float] = {}
        self._equity: float | None = None
        for symbol in sorted(market._unobserved_symbols & state.holdings.keys()):
            holding = state.holdings[symbol]
            si = market.symbol_index(symbol)
            if holding.quantity != 0 and si in market._unobserved:
                market.require_observed(
                    si, holding.held_since, self.h + _HOUR, "continuous_position_valuation"
                )

    def cap(self, s: str) -> float:
        """``participation * sum(quote_volume[k - lookback .. k - 1])`` for ``s`` (NaN as 0)."""

        if math.isinf(self.config.participation):
            return math.inf
        cap = self._caps.get(s)
        if cap is None:
            lookback = self.config.participation_lookback_hours
            if self.k < lookback:
                raise ValueError(_no_prefix(lookback, self.k, self.h))
            si = self.market.symbol_index(s)
            lo = self.k - lookback
            if si in self.market._unobserved:
                self.market.require_observed(
                    si, self.market.hours[lo], self.h, "participation_quote_volume"
                )
            volume = float(np.nansum(self.market.quote_volume[lo : self.k, si]))
            cap = self._caps[s] = self.config.participation * volume
        return cap

    def price(self, s: str) -> float | None:
        """The hour's reference price for ``s``: its open when the bar trades, else the last traded
        close before the hour (``None`` if it never traded)."""

        si = self.market.symbol_index(s)
        self.market.require_hour(self.k, si, "opening_price")
        if self.market.traded[self.k, si]:
            return float(self.market.open[self.k, si])
        return self.market.last_traded_close(self.k - 1, si)

    def equity(self) -> float:
        """``cash + sum(q * price)`` at the hour's reference prices, frozen at its first use. Every
        caller asks before it changes the state, so it is always the post-funding opening equity."""

        if self._equity is None:
            state = self.state
            total = state.cash
            for s in sorted(state.holdings):
                price = self.price(s)
                if price is None:
                    raise ValueError(_no_price(s, self.h))
                total += state.holdings[s].quantity * price
            self._equity = total
        return self._equity


class Recorder:
    """Everything the engine did, in order: fills, events, funding charges, the positions each
    rebalance left, and the hourly equity marks. Use one recorder per engine state. Between an
    hour's ``rebalance`` and its ``step_hour`` the recorder also holds the hour in progress."""

    def __init__(self) -> None:
        self.fills: list[tuple] = []
        self.events: list[tuple] = []
        self.funding: list[tuple] = []
        self.positions: list[tuple] = []
        self.exposures: list[tuple] = []
        self.equity: list[tuple[pd.Timestamp, float]] = []
        self._hour: _Hour | None = None

    def fill(self, time, symbol, quantity, price, notional, cost, reason) -> None:
        self.fills.append((time, symbol, quantity, price, notional, cost, reason))

    def event(self, time: pd.Timestamp, symbol: str, kind: str, detail: str) -> None:
        if kind not in EVENT_KINDS:
            raise ValueError(f"unknown event kind {kind!r}; kinds: {EVENT_KINDS}")
        self.events.append((time, symbol, kind, detail))

    def funding_charge(self, time, symbol, quantity, mark, rate, amount) -> None:
        self.funding.append((time, symbol, quantity, mark, rate, amount))

    def position(self, week, symbol, quantity, stop_price, entry_price, weight_at_entry) -> None:
        self.positions.append((week, symbol, quantity, stop_price, entry_price, weight_at_entry))

    def mark(self, time: pd.Timestamp, equity: float) -> None:
        self.equity.append((time, equity))

    def fills_frame(self) -> pd.DataFrame:
        return _frame(self.fills, FILL_COLUMNS)

    def events_frame(self) -> pd.DataFrame:
        """Events sorted stably by (time, symbol, kind). Symbols are processed in name order while
        1m stops, exits and settlements carry their own times inside the hour."""

        rows = sorted(self.events, key=lambda event: (event[0], event[1], event[2]))  # stable
        return _frame(rows, EVENT_COLUMNS)

    def funding_frame(self) -> pd.DataFrame:
        return _frame(self.funding, FUNDING_COLUMNS)

    def positions_frame(self) -> pd.DataFrame:
        return _frame(self.positions, POSITION_COLUMNS)

    def equity_series(self) -> pd.Series:
        index = pd.DatetimeIndex(
            [t for t, _ in self.equity], dtype="datetime64[us, UTC]", name="time"
        )
        return pd.Series([e for _, e in self.equity], index=index, dtype="float64", name="equity")

    def _hour_for(
        self, state: EngineState, market: MarketData, k: int, config: EngineConfig, m: float
    ) -> _Hour:
        """The open hour ``k`` of ``state``, opened now if no hour is open."""

        hour = self._hour
        if hour is not None:
            if hour.state is state and hour.market is market and hour.k == k:
                if hour.config != config or hour.m != m:
                    raise ValueError(
                        "the rebalance and the step of one hour must share config and multiplier"
                    )
                return hour
            raise RuntimeError(f"hour {hour.h} is still open: finish it with step_hour first")
        if state.hour_open:
            raise RuntimeError(
                f"the state is in the middle of the hour at {state.time}, opened by another "
                "recorder: finish it with that recorder"
            )
        if not 0 <= k < len(market.hours):
            raise IndexError(f"hour index {k} is outside the market's {len(market.hours)} hours")
        h = market.hours[k]
        if state.time != h:
            raise ValueError(
                f"the state is at {state.time} but hour {k} starts at {h}: hours run in order, "
                "each once"
            )
        hour = self._hour = _Hour(state, market, k, config, m)
        state.hour_open = True
        return hour

    def _finish_hour(self, hour: _Hour) -> None:
        if self._hour is not hour:
            raise RuntimeError("finishing an hour that is not the open one")
        self._hour = None


def initial_state(start: pd.Timestamp, config: EngineConfig) -> EngineState:
    """A flat book holding ``config.initial_equity`` in cash at ``start``."""

    return EngineState(
        time=aware_utc(start, "start"),
        cash=float(config.initial_equity),
        holdings={},
        pending={},
        high_water=float(config.initial_equity),
    )


def _observation_atomic(action):
    """A refused data dependency cannot publish a partially mutated account or recorder.

    The copy is needed only for an affected symbol in actual holdings/orders. Valid runs
    keep their original arithmetic and order; empty/zero-weight books do not need a price.
    """

    @functools.wraps(action)
    def guarded(state, *args, **kwargs):
        market = kwargs.get("market") or next(item for item in args if isinstance(item, MarketData))
        if not market._unobserved:
            return action(state, *args, **kwargs)
        symbols = set(state.holdings) | set(state.pending) | set(state.deferred)
        week = kwargs.get("week") or next(
            (item for item in args if isinstance(item, WeekBook)), None
        )
        if week is not None and isinstance(week.book, Book):
            symbols.update(
                position.symbol for position in week.book.positions if position.weight != 0
            )
        if not symbols.intersection(market._unobserved_symbols):
            return action(state, *args, **kwargs)
        out = kwargs["out"]
        saved = copy.deepcopy(state)
        prior_hour = out._hour
        if prior_hour is not None:
            prior_hour = copy.copy(prior_hour)
            prior_hour.at_open = set(prior_hour.at_open)
            prior_hour.cap_used = dict(prior_hour.cap_used)
            prior_hour._caps = dict(prior_hour._caps)
        lengths = {
            name: len(getattr(out, name))
            for name in ("fills", "events", "funding", "positions", "exposures", "equity")
        }
        try:
            return action(state, *args, **kwargs)
        except UnobservedTradeDataError as error:
            error.cost_multiplier = kwargs["m"]
            evidence = getattr(error, "evidence", {})
            evidence["action"] = action.__name__
            evidence["account_before_action"] = _dependency_state(saved)
            checkpoint = copy.copy(saved)
            checkpoint.hour_open = False
            evidence["complete_account_before_action"] = dict(
                account=checkpoint.to_json(), hour_open=saved.hour_open
            )
            if week is not None and isinstance(week.book, Book):
                evidence["intended_positions"] = [
                    dict(symbol=p.symbol, weight=p.weight, stop=p.stop)
                    for p in week.book.positions
                    if p.weight != 0
                ]
            error.evidence = evidence
            state.__dict__.clear()
            state.__dict__.update(saved.__dict__)
            checkpoint = copy.copy(state)
            checkpoint.hour_open = False
            evidence["complete_account_after_action"] = dict(
                account=checkpoint.to_json(), hour_open=state.hour_open
            )
            out._hour = prior_hour
            for name, length in lengths.items():
                del getattr(out, name)[length:]
            raise

    return guarded


def _dependency_state(state):
    """Private failure evidence, explicitly including an uncommitted open-hour flag."""
    return dict(
        time=state.time.isoformat(),
        cash=state.cash,
        hour_open=state.hour_open,
        holdings={
            symbol: dict(quantity=held.quantity, held_since=held.held_since.isoformat())
            for symbol, held in sorted(state.holdings.items())
        },
        pending=dict(sorted(state.pending.items())),
        deferred=dict(sorted(state.deferred.items())),
        ruined=state.ruined,
        halted=state.halted,
        operational_halt=state.operational_halt,
    )


@_observation_atomic
def rebalance(
    state: EngineState,
    week: WeekBook,
    market: MarketData,
    k: int,
    *,
    m: float,
    config: EngineConfig,
    out: Recorder,
) -> None:
    """Step 2 of hour ``k``: trade the holdings to ``week``'s book at the hour's open.

    Hour ``k``'s funding is charged first if it has not been (rule 1 precedes rule 2), so
    ``rebalance`` followed by ``step_hour`` processes the hour exactly as ``simulate`` does. Call it
    at most once per hour, before that hour's ``step_hour``.
    """

    hour = out._hour_for(state, market, k, config, m)
    if execution_time(week, config) != hour.h:
        raise ValueError(f"the book for {week.decision_time} cannot trade at {hour.h}")
    if hour.rebalanced:
        raise RuntimeError(f"hour {hour.h} was already rebalanced")
    _apply_funding(state, hour, out)
    _deferred_closes(state, hour, out)
    hour.rebalanced = True
    for cutoff in week.superseded:
        out.event(
            hour.h,
            "",
            "decision_superseded",
            f"unexecuted decision {cutoff.isoformat()} superseded by "
            f"{week.decision_time.isoformat()}",
        )
    if not state.ruined and not (state.halted or state.operational_halt):
        _rebalance(state, week, hour, out)
        if week.status != "valid":
            state.operational_halt = True
    elif state.halted or state.operational_halt:
        _governor_exits(state, hour, out)


@functools.lru_cache(maxsize=64)
def _parsed_account_resets(resets: tuple) -> tuple:
    return tuple(pd.Timestamp(r) for r in resets)


def _maybe_account_phase_reset(
    state: EngineState, config: EngineConfig, hour_start, when, equity: float, out: Recorder
) -> None:
    """V62-A5: at a configured phase boundary the drawdown-governor overlay restarts.

    Only the ACCOUNT OVERLAY resets (halt flag, pending governor exits, high-water anchor); the
    holdings, marks and the strategy's own path are untouched — a desk carries its book into the
    new phase. Ruin is terminal and never resets. Each boundary applies exactly once.
    """
    if not config.account_reset_times or state.ruined or not equity > 0:
        return
    for reset in _parsed_account_resets(config.account_reset_times):
        if hour_start < reset <= when:
            was_halted = state.halted
            state.halted = False
            state.pending = {}
            state.high_water = equity
            out.event(
                when, "", "account_phase_reset",
                f"governor overlay restart (halted_before={was_halted}, equity_anchor={equity!r})",
            )


@_observation_atomic
def step_hour(
    state: EngineState,
    market: MarketData,
    k: int,
    *,
    m: float,
    config: EngineConfig,
    out: Recorder,
) -> None:
    """Process hour ``k``: funding and the deferred delisting closes (unless ``rebalance`` already
    did them), the per-symbol events (delisting exit, stop, pending reduction, no-notice
    termination, settlement residual), then the mark and the ruin test. Advances ``state.time`` to
    the end of the hour and closes it."""

    hour = out._hour_for(state, market, k, config, m)
    _apply_funding(state, hour, out)
    _deferred_closes(state, hour, out)
    if (state.halted or state.operational_halt) and not state.ruined:
        _governor_exits(state, hour, out)
    if not state.ruined:
        for s in sorted(state.holdings):
            _symbol_events(state, s, hour, out)
    equity = 0.0 if state.ruined else _marked_equity(state, market, k)
    if not state.ruined and not equity > 0.0:
        # stamped at the mark that finds it (h + 1h), after the hour's own events
        _ruin(state, out, hour.h + _HOUR, f"equity {equity!r} at the close of the hour")
        equity = 0.0
    if equity > 0:
        for symbol, holding in sorted(state.holdings.items()):
            mark = market.last_traded_close(k, market.symbol_index(symbol))
            if mark is not None:
                out.exposures.append((hour.h + _HOUR, symbol, holding.quantity * mark / equity))
    # V62-A5: phase-boundary overlay reset applies at the boundary mark, before the HWM update
    _maybe_account_phase_reset(state, config, hour.h, hour.h + _HOUR, equity, out)
    state.high_water = max(state.high_water, equity)
    if state.high_water > 0:
        drawdown = 1.0 - equity / state.high_water
        state.maximum_drawdown = max(state.maximum_drawdown, drawdown)
        if drawdown >= POLICY.evidence.governor_drawdown and not state.halted:
            state.halted = True
            for symbol, holding in state.holdings.items():
                state.pending[symbol] = -holding.quantity
            out.event(
                hour.h + _HOUR, "", "portfolio_halt", "drawdown governor: increases forbidden"
            )
    out.mark(hour.h + _HOUR, equity)
    out._finish_hour(hour)
    state.time = hour.h + _HOUR
    state.hour_open = False


def _governor_exits(state: EngineState, hour: _Hour, out: Recorder) -> None:
    """A prior completed mark requested these exits. Never fill at that mark's past price."""
    for symbol in sorted(state.holdings):
        if symbol in hour.at_open:
            continue
        holding = state.holdings[symbol]
        si = hour.market.symbol_index(symbol)
        if hour.market.traded[hour.k, si]:
            _fill(
                state,
                symbol,
                -holding.quantity,
                float(hour.market.open[hour.k, si]),
                "portfolio_stop" if state.halted else "operational_exit",
                hour=hour,
                out=out,
            )
            hour.at_open.add(symbol)
        else:
            state.pending[symbol] = -holding.quantity


def simulate(
    books: Sequence[WeekBook],
    market: MarketData,
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    cost_multiplier: float,
    config: EngineConfig,
    state: EngineState | None = None,
) -> SimResult:
    """Run the hours ``[start, end)``, trading each book at its decision hour.

    Starts flat at ``config.initial_equity`` or continues from ``state``, which must be at
    ``start``; the caller's state is not modified. Books outside the window are ignored. Positions
    still open at ``end`` stay open: there is no liquidation at the end.

    With a finite participation the market must hold ``participation_lookback_hours`` hours before
    ``start`` (the cap of the first hours reads them); a market that does not is refused.

    ``daily_returns`` samples equity at the UTC midnights inside ``[start, end]``. A run split at a
    mid-day hour therefore drops the return of the day it splits: concatenating the two runs'
    ``daily_returns`` is not the single run's. A desk that runs in pieces derives its daily returns
    from the concatenated ``hourly_equity`` instead; the hourly equity, fills, events and funding
    of the pieces concatenate exactly.
    """

    start, end = aware_utc(start, "start"), aware_utc(end, "end")
    k0 = market.hour_index(start)
    k1 = len(market.hours) if end == market.hours[-1] + _HOUR else market.hour_index(end)
    if k1 <= k0:
        raise ValueError(f"end {end} is not after start {start}")
    lookback = config.participation_lookback_hours
    if not math.isinf(config.participation) and k0 < lookback:
        raise ValueError(_no_prefix(lookback, k0, start))
    m = float(cost_multiplier)
    if not (math.isfinite(m) and m >= 0.0):
        raise ValueError(f"the cost multiplier must be finite and >= 0, got {cost_multiplier!r}")
    due = {t: w for t, w in due_books(books, config).items() if start <= t < end}
    for t in due:
        market.hour_index(t)
    if state is not None and state.hour_open:
        raise RuntimeError(
            f"the state is in the middle of the hour at {state.time}: finish it with "
            "step_hour first"
        )
    if state is None:
        state = initial_state(start, config)
    elif state.time != start:
        raise ValueError(f"the state is at {state.time}, not at the window start {start}")
    else:
        state = copy.deepcopy(state)
    out = Recorder()
    try:
        opening = _opening_equity(state, market, k0)
    except UnobservedTradeDataError as error:
        error.cost_multiplier = m
        evidence = getattr(error, "evidence", {})
        evidence["account_before_action"] = _dependency_state(state)
        evidence["action"] = "opening_equity"
        error.evidence = evidence
        raise
    hours = market.hours
    for k in range(k0, k1):
        week = due.get(hours[k])
        if week is not None:
            rebalance(state, week, market, k, m=m, config=config, out=out)
        step_hour(state, market, k, m=m, config=config, out=out)
    hourly = out.equity_series()
    return SimResult(
        hourly_equity=hourly,
        daily_returns=_daily_returns(hourly, opening, start, end),
        fills=out.fills_frame(),
        events=out.events_frame(),
        weekly_positions=out.positions_frame(),
        final_state=state,
        cost_multiplier=m,
        funding=out.funding_frame(),
        exposures=_frame(out.exposures, EXPOSURE_COLUMNS),
        execution_schedule={
            **{w.decision_time: None for w in books},
            **{w.decision_time: t for t, w in due.items()},
        },
    )


# --------------------------------------------------------------------------------------------------
# the rules


def _apply_funding(state: EngineState, hour: _Hour, out: Recorder) -> None:
    """Rule 1: charge hour k's funding events on held symbols, in symbol order, once per hour. The
    mark falls back to the hour's open, then to the last traded close."""

    if hour.funded:
        return
    hour.funded = True
    if state.ruined or not state.holdings:
        return
    market = hour.market
    for i in market.funding_at(hour.k):
        s = market.symbols[int(market.funding_symbol[i])]
        holding = state.holdings.get(s)
        if holding is None:
            continue
        market.require_hour(hour.k, market.symbol_index(s), "funding_notional")
        mark = float(market.funding_mark[i])
        if not math.isfinite(mark):
            mark = hour.price(s)
            if mark is None:
                raise ValueError(_no_price(s, hour.h))
        _charge_funding(state, s, holding.quantity, mark, float(market.funding_rate[i]), hour, out)


def _deferred_closes(state: EngineState, hour: _Hour, out: Recorder) -> None:
    """Rule 1b: a delisting close deferred to the next traded open (rule 3a with no 1m price) fills
    at this hour's open, as ``delisting_1h``: an order placed for this open precedes the rebalance
    and every stop of the hour. It is tried once; a participation-capped remainder is a plain
    pending reduction from then on (stop first, then the retry)."""

    if hour.opened:
        return
    hour.opened = True
    if state.ruined or not state.deferred:
        return
    market, k = hour.market, hour.k
    for s in sorted(state.deferred):
        holding = state.holdings.get(s)
        if holding is None:
            del state.deferred[s]  # nothing left to close
            continue
        si = market.symbol_index(s)
        if not market.traded[k, si]:
            continue  # no traded open yet: the close keeps waiting
        notice = state.deferred.pop(s)
        hour.at_open.add(s)
        price = float(market.open[k, si])
        out.event(
            hour.h, s, "delisting", f"{notice}: the deferred close fills at the open {price!r}"
        )
        _fill(state, s, -holding.quantity, price, "delisting_1h", hour=hour, out=out)


def _charge_funding(
    state: EngineState, s: str, q: float, mark: float, rate: float, hour: _Hour, out: Recorder
) -> None:
    """A funding cashflow: never a trade, so it changes cash and nothing else."""

    if q != 0:
        hour.market.require_hour(hour.k, hour.market.symbol_index(s), "funding_notional")
    amount = q * mark * rate
    state.cash -= amount
    out.funding_charge(hour.h, s, q, mark, rate, -amount)


def _rebalance(state: EngineState, week: WeekBook, hour: _Hour, out: Recorder) -> None:
    """Rule 2: net the holdings to the book. See ``rebalance``."""

    market, k, h = hour.market, hour.k, hour.h
    equity = hour.equity()
    if not equity > 0.0:
        _ruin(state, out, h, f"equity {equity!r} at the rebalance")
        return
    if week.status == "valid":
        book = _book_positions(week.book, market)
    else:
        book = {}
        detail = f"{week.status}: {week.detail}" if week.detail else week.status
        out.event(h, "", "invalid_week", detail)
    state.pending.clear()  # the new book supersedes every retry of the old one
    symbols = sorted(set(state.holdings) | set(book))
    prices = {s: hour.price(s) for s in symbols}
    targets: dict[str, float] = {}
    for s, (weight, _stop) in book.items():
        price = prices[s]
        if price is None:
            out.event(h, s, "no_fill", "no traded price yet: the position stays in cash")
            continue
        targets[s] = weight * equity / price

    reductions: list[tuple[str, float]] = []
    increases: list[tuple[str, float]] = []
    for s in symbols:
        holding = state.holdings.get(s)
        q = 0.0 if holding is None else holding.quantity
        t = targets.get(s, 0.0)
        if q != 0.0 and (t == 0.0 or (t > 0.0) != (q > 0.0)):
            reductions.append((s, -q))  # a close, or the close half of a sign flip
            if t != 0.0:
                increases.append((s, t))
        elif abs(t) < abs(q):
            reductions.append((s, t - q))
        elif abs(t) > abs(q):
            increases.append((s, t - q))

    for s, dq in reductions:
        si = market.symbol_index(s)
        if market.traded[k, si]:
            reason = "delisting_1h" if _delisted(market, s, state.holdings[s], h) else "rebalance"
            _fill(state, s, dq, float(market.open[k, si]), reason, hour=hour, out=out)
        else:
            state.pending[s] = state.pending.get(s, 0.0) + dq
            out.event(h, s, "pending", f"no traded bar at the rebalance: {dq!r} waits for one")

    orders: list[tuple[str, float, float]] = []
    for s, dq in increases:
        si = market.symbol_index(s)
        holding = state.holdings.get(s)
        if not market.traded[k, si]:
            out.event(h, s, "no_fill", f"no traded bar at the rebalance: {dq!r} stays in cash")
        elif holding is not None and (holding.quantity > 0.0) != (dq > 0.0):
            out.event(
                h, s, "no_fill", f"the opposite position is still closing: {dq!r} stays in cash"
            )
        else:
            orders.append((s, dq, float(market.open[k, si])))
    gross = 0.0
    for s in sorted(state.holdings):
        gross += abs(state.holdings[s].quantity) * prices[s]
    wanted = 0.0
    for _s, dq, px in orders:
        wanted += abs(dq) * px
    limit = equity * (1.0 + _GROSS_TOLERANCE)
    if wanted == 0.0 or gross + wanted <= limit:
        scale = 1.0  # nothing to buy, or room for all of it
    else:
        scale = max(0.0, (limit - gross) / wanted)
    if scale < 1.0 and (1.0 - scale) * wanted > hour.config.dust_fraction * equity:
        out.event(h, "", "no_fill", f"increases scaled by {scale!r} to keep gross within equity")
    if scale > 0.0:
        for s, dq, px in orders:
            _fill(state, s, dq * scale, px, "rebalance", hour=hour, out=out)

    for s, (weight, stop) in book.items():
        holding = state.holdings.get(s)
        if holding is None or weight == 0.0 or (weight > 0.0) != (holding.side > 0):
            continue  # not held, or an opposite position still closing: it keeps its stop
        price = prices[s]
        holding.entry_price = price
        holding.entry_time = h
        holding.stop_price = price * (1.0 - stop) if holding.side > 0 else price * (1.0 + stop)
    for s in sorted(state.holdings):
        holding = state.holdings[s]
        if not math.isfinite(holding.stop_price):
            raise RuntimeError(f"{s} was opened at {h} without a stop")
        weight = holding.quantity * prices[s] / equity
        out.position(h, s, holding.quantity, holding.stop_price, holding.entry_price, weight)


def _symbol_events(state: EngineState, s: str, hour: _Hour, out: Recorder) -> None:
    """Rule 3 for one held symbol: (a) delisting exit, (b) stop, (c) pending reduction,
    (d) no-notice termination, (e) settlement residual."""

    market, k, h = hour.market, hour.k, hour.h
    si = market.symbol_index(s)
    traded = bool(market.traded[k, si])

    exited = s in hour.at_open  # its deferred delisting close was tried at this open
    for exit_ in market.exits_at(si, k):  # (a)
        holding = state.holdings.get(s)
        if holding is None:
            break
        exited = True
        _delisting_exit(state, s, exit_, holding, hour, out)

    stopped = False
    holding = state.holdings.get(s)
    if holding is not None and traded and not exited:  # (b)
        hit = _stop_hit(holding, market, k, si)
        if hit is not None:
            price, reason = hit
            stopped = True
            out.event(h, s, "stop", f"{reason}: stop {holding.stop_price!r}, filled at {price!r}")
            _fill(state, s, -holding.quantity, price, reason, hour=hour, out=out)

    # (c) A pending reduction is retried from the hour after the one that left it: never in a
    # rebalance hour (every pending reduction then is the rebalance's own remainder) nor after this
    # hour's exit, deferred close or stop already tried to sell the whole position.
    holding = state.holdings.get(s)
    retry = traded and not (hour.rebalanced or exited or stopped) and s in state.pending
    if holding is not None and retry:
        dq = state.pending.pop(s)
        dq = max(dq, -holding.quantity) if holding.quantity > 0.0 else min(dq, -holding.quantity)
        reason = "delisting_1h" if _delisted(market, s, holding, h) else "pending"
        _fill(state, s, dq, float(market.open[k, si]), reason, hour=hour, out=out)

    holding = state.holdings.get(s)
    if holding is not None and market.termination_index(si) == k:  # (d)
        price, since = _worst_price(market, si, holding, hour)
        out.event(
            h,
            s,
            "SETTLEMENT_WITHOUT_NOTICE",
            f"last real bar, no notice: closed at the worst traded price {price!r} since {since}",
        )
        _fill(state, s, -holding.quantity, price, "no_notice", hour=hour, out=out)

    for exit_ in market.settlements_at(si, k):  # (e)
        holding = state.holdings.get(s)
        if holding is None:
            break
        last = market.last_traded_close(k, si)
        if last is None:
            raise ValueError(_no_price(s, h))
        haircut = -_SETTLEMENT_HAIRCUT if holding.quantity > 0.0 else _SETTLEMENT_HAIRCUT
        price = last * (1.0 + haircut)
        out.event(
            exit_.settlement_at,
            s,
            "DELIVERY_RESIDUAL_POSITION",
            f"{exit_.notice_id}: {holding.quantity!r} still open at settlement, settled at "
            f"{price!r} (last close {last!r})",
        )
        _fill(
            state,
            s,
            -holding.quantity,
            price,
            "settlement_residual",
            hour=hour,
            out=out,
            time=exit_.settlement_at,
        )


def _delisting_exit(
    state: EngineState, s: str, exit_: DelistingExit, holding: Holding, hour: _Hour, out: Recorder
) -> None:
    """Rule 3a. A stop touched on the 1m bars before the exit wins; else the exit fills at its 1m
    price; with no 1m price a touch of the 1h bar wins (conservative); else the whole position is
    deferred to the next traded 1h open, where ``_deferred_closes`` sells it before any stop."""

    market, k, h = hour.market, hour.k, hour.h
    si = market.symbol_index(s)
    window = market.window(exit_)
    if window is not None:
        market.require_observed(
            si, max(h, holding.held_since), exit_.exit_time, "minute_stop_search", minutes=True
        )
    touch = None if window is None else _minute_stop(window, holding, h, exit_.exit_time)
    if touch is not None:
        when, price, reason = touch
        out.event(
            when,
            s,
            "stop",
            f"{reason} on the 1m bars before delisting exit {exit_.notice_id}: stop "
            f"{holding.stop_price!r}, filled at {price!r}",
        )
        _fill(state, s, -holding.quantity, price, reason, hour=hour, out=out, time=when)
        return
    if exit_.exit_price is not None:
        when = market.exit_fill_time(exit_)
        market.require_observed(
            si,
            exit_.exit_time,
            when + pd.Timedelta(microseconds=1),
            "first_traded_minute_exit",
            minutes=True,
        )
        out.event(
            when,
            s,
            "delisting",
            f"{exit_.notice_id}: exit at the {when.isoformat()} 1m open {exit_.exit_price!r}",
        )
        _fill(
            state,
            s,
            -holding.quantity,
            exit_.exit_price,
            "delisting",
            hour=hour,
            out=out,
            time=when,
        )
        return
    hit = _stop_hit(holding, market, k, si) if market.traded[k, si] else None
    if hit is not None:
        price, reason = hit
        out.event(
            h,
            s,
            "stop",
            f"{reason}: no 1m exit price for {exit_.notice_id}, so the 1h stop touch wins: stop "
            f"{holding.stop_price!r}, filled at {price!r}",
        )
        _fill(state, s, -holding.quantity, price, reason, hour=hour, out=out)
        return
    state.deferred[s] = exit_.notice_id
    out.event(
        exit_.exit_time,
        s,
        "delisting",
        f"{exit_.notice_id}: no 1m exit price; closes at the next traded 1h open",
    )


def _fill(
    state: EngineState,
    s: str,
    dq: float,
    px: float,
    reason: str,
    *,
    hour: _Hour,
    out: Recorder,
    time: pd.Timestamp | None = None,
) -> float:
    """The single fill primitive: the only code that trades, and the only place cash and quantities
    change (funding, ruin and the flat start aside).

    The order is clipped to what is left of the symbol-hour's participation cap, which every fill in
    the hour shares. Forced closures are exempt. A clipped reduction's remainder goes pending and is
    retried hourly; a clipped increase's remainder stays in cash. The fill charges
    ``|dq| * px * (fee + slippage + extra) * m / 1e4``, where ``extra`` is the stop surcharge for
    ``stop*`` fills and the delisting one for ``delisting*``. Float dust (``|q| * px <= dust * E``)
    is snapped to zero. Returns the executed quantity.
    """

    if reason not in FILL_REASONS:
        raise ValueError(f"unknown fill reason {reason!r}")
    if not (math.isfinite(dq) and math.isfinite(px) and px >= 0.0):
        raise ValueError(f"{s}: cannot fill {dq!r} at {px!r}")
    if dq == 0.0:
        return 0.0
    when = hour.h if time is None else time
    si = hour.market.symbol_index(s)
    hour.market.require_hour(hour.k, si, "fill_price")
    if when != hour.h:
        hour.market.require_observed(
            si, hour.h, when + pd.Timedelta(microseconds=1), "minute_fill_price", minutes=True
        )
    holding = state.holdings.get(s)
    q_old = 0.0 if holding is None else holding.quantity
    reducing = q_old != 0.0 and (dq > 0.0) != (q_old > 0.0)
    if reducing and abs(dq) > abs(q_old):
        raise ValueError(f"{s}: a fill of {dq!r} would flip {q_old!r}; close and open separately")
    equity = hour.equity()  # read before this fill changes anything
    config = hour.config
    executed = dq
    if reason not in _FORCED and not math.isinf(config.participation):
        used = hour.cap_used.get(s, 0.0)
        room = max(0.0, hour.cap(s) - used)
        if abs(dq) * px > room:
            executed = math.copysign(room / px, dq)
        hour.cap_used[s] = used + abs(executed) * px
    remainder = dq - executed
    if executed != 0.0:
        cost = abs(executed) * px * _bps(reason, config) * hour.m / 10_000.0
        state.cash -= executed * px + cost
        q_new = q_old + executed
        if q_new != 0.0 and abs(q_new) * px <= config.dust_fraction * equity:
            out.event(when, s, "dust", f"{q_new!r} left by a {reason} fill snapped to zero")
            q_new = 0.0
        if q_new == 0.0:
            state.holdings.pop(s, None)
            state.pending.pop(s, None)
            state.deferred.pop(s, None)
        elif holding is None:
            side = 1 if q_new > 0.0 else -1
            # the stop: see _rebalance; a new holding (an open, or the open half of a flip once
            # the old side closed) is held since now
            state.holdings[s] = Holding(q_new, side, math.nan, px, when, when)
        else:
            holding.quantity = q_new
        out.fill(when, s, executed, px, abs(executed) * px, cost, reason)
    if remainder != 0.0:
        if not reducing:
            out.event(
                when,
                s,
                "no_fill",
                f"{reason}: {remainder!r} of {dq!r} is over the participation cap: stays in cash",
            )
        elif s in state.holdings:
            state.pending[s] = state.pending.get(s, 0.0) + remainder
            out.event(
                when,
                s,
                "pending",
                f"{reason}: {remainder!r} of {dq!r} is over the participation cap: retried hourly",
            )
    _clip_pending(state, s)
    return executed


def _ruin(state: EngineState, out: Recorder, time: pd.Timestamp, detail: str) -> None:
    """Equity <= 0: the book is wiped and stays at zero."""

    state.cash = 0.0
    state.holdings.clear()
    state.pending.clear()
    state.deferred.clear()
    state.ruined = True
    out.event(time, "", "ruin", detail)


# --------------------------------------------------------------------------------------------------
# helpers


def _bps(reason: str, config: EngineConfig) -> float:
    extra = 0.0
    if reason.startswith("stop") or reason == "portfolio_stop":
        extra = config.stop_extra_bps
    elif reason.startswith("delisting"):
        extra = config.delisting_extra_bps
    return config.fee_bps + config.slippage_bps + extra


def _stop_hit(holding: Holding, market: MarketData, k: int, si: int) -> tuple[float, str] | None:
    """The 1h stop rule, gap-aware: long ``low <= S`` fills at ``min(open, S)``, short ``high >= S``
    at ``max(open, S)``; ``stop_gap`` when the open is already through the stop."""

    market.require_hour(k, si, "stop_price_range")
    stop = holding.stop_price
    o = float(market.open[k, si])
    if holding.side > 0:
        if market.low[k, si] <= stop:
            return min(o, stop), ("stop_gap" if o <= stop else "stop")
    elif market.high[k, si] >= stop:
        return max(o, stop), ("stop_gap" if o >= stop else "stop")
    return None


def _minute_stop(
    window: MinuteWindow, holding: Holding, h: pd.Timestamp, exit_time: pd.Timestamp
) -> tuple[pd.Timestamp, float, str] | None:
    """The first traded 1m bar in ``[h, exit_time)`` that touches the stop, as (time, price,
    reason), with the same gap-aware price rule as ``_stop_hit``."""

    times = window.open_time
    lo = int(np.searchsorted(times, np.datetime64(h.value // 1000, "us"), "left"))
    hi = int(np.searchsorted(times, np.datetime64(exit_time.value // 1000, "us"), "left"))
    stop = holding.stop_price
    for i in range(lo, hi):
        if not window.trades[i] > 0:
            continue  # a bar that never traded cannot touch a stop
        o = float(window.open[i])
        when = pd.Timestamp(times[i]).tz_localize("UTC")
        if holding.side > 0:
            if window.low[i] <= stop:
                return when, min(o, stop), ("stop_gap" if o <= stop else "stop")
        elif window.high[i] >= stop:
            return when, max(o, stop), ("stop_gap" if o >= stop else "stop")
    return None


def _worst_price(
    market: MarketData, si: int, holding: Holding, hour: _Hour
) -> tuple[float, pd.Timestamp]:
    """Rule 3d: the worst adverse traded price over ``[max(held_since, h - lookback), h]`` (the
    lowest low for a long, the highest high for a short), and the start of that window. The window
    runs from the start of the continuous holding, never from the last Monday that re-based its
    entry (ruling R-NO-NOTICE-WINDOW)."""

    lookback = pd.Timedelta(days=hour.config.no_notice_lookback_days)
    since = max(holding.held_since, hour.h - lookback)
    market.require_observed(si, since, hour.h + _HOUR, "forced_worst_price_extrema")
    rows = slice(int(market.hours.searchsorted(since, side="left")), hour.k + 1)
    traded = market.traded[rows, si]
    if holding.quantity > 0.0:
        values = market.low[rows, si][traded]
        if values.size:
            return float(values.min()), since
    else:
        values = market.high[rows, si][traded]
        if values.size:
            return float(values.max()), since
    last = market.last_traded_close(hour.k, si)
    if last is None:
        raise ValueError(_no_price(market.symbols[si], hour.h))
    return last, since


def _delisted(market: MarketData, s: str, holding: Holding, h: pd.Timestamp) -> bool:
    """Whether a delisting exit of ``s`` already passed while ``holding`` was held -- since
    ``held_since``, which no Monday re-bases (R-NO-NOTICE-WINDOW semantics) --: closing what is
    left of it is a delisting fill (``delisting_1h``), with the delisting surcharge."""

    return any(
        holding.held_since <= exit_.exit_time < h
        for exit_ in market.exits_of(market.symbol_index(s))
    )


def _clip_pending(state: EngineState, s: str) -> None:
    """Keep ``pending[s]`` a reduction of the current holding: opposite in sign, never larger."""

    pending = state.pending.get(s)
    if pending is None:
        return
    holding = state.holdings.get(s)
    if holding is None or pending == 0.0 or (pending > 0.0) == (holding.quantity > 0.0):
        del state.pending[s]
    elif abs(pending) > abs(holding.quantity):
        state.pending[s] = -holding.quantity


def _book_positions(book: Book | None, market: MarketData) -> dict[str, tuple[float, float]]:
    """``{symbol: (weight, stop)}`` in symbol order. The broker validates books against the rules;
    this only refuses what the engine cannot trade at all."""

    if not isinstance(book, Book):
        raise TypeError(f"a valid week needs a Book, got {type(book).__name__}")
    positions: dict[str, tuple[float, float]] = {}
    for position in book.positions:
        s = position.symbol
        market.symbol_index(s)
        if s in positions:
            raise ValueError(f"the book names {s} twice")
        weight, stop = float(position.weight), float(position.stop)
        if not math.isfinite(weight):
            raise ValueError(f"{s}: weight {position.weight!r} is not finite")
        if not (math.isfinite(stop) and 0.0 <= stop < 1.0):
            raise ValueError(f"{s}: stop distance {position.stop!r} is not in [0, 1)")
        positions[s] = (weight, stop)
    return {s: positions[s] for s in sorted(positions) if positions[s][0] != 0.0}


def _marked_equity(state: EngineState, market: MarketData, k: int) -> float:
    """``cash + sum(q * close)`` at the end of hour ``k``, at the last traded close where bar ``k``
    did not trade."""

    total = state.cash
    for s in sorted(state.holdings):
        price = market.last_traded_close(k, market.symbol_index(s))
        if price is None:
            raise ValueError(_no_price(s, market.hours[max(k, 0)]))
        total += state.holdings[s].quantity * price
    return total


def _opening_equity(state: EngineState, market: MarketData, k0: int) -> float:
    """Equity at the window start: the mark at the end of hour ``k0 - 1``."""

    if state.ruined:
        return 0.0
    if not state.holdings:
        return state.cash
    return _marked_equity(state, market, k0 - 1)


def _daily_returns(
    hourly: pd.Series, opening: float, start: pd.Timestamp, end: pd.Timestamp
) -> pd.Series:
    """Equity at every UTC midnight in ``[start, end]``; ``r_d = E(d + 1) / E(d) - 1`` (0 after
    ruin)."""

    days = []
    day, last = start.ceil("D"), end.floor("D")
    while day <= last:
        days.append(day)
        day += pd.Timedelta(days=1)
    values = [opening if day == start else float(hourly.loc[day]) for day in days]
    returns = [b / a - 1.0 if a > 0.0 else 0.0 for a, b in itertools.pairwise(values)]
    index = pd.DatetimeIndex(days[:-1], dtype="datetime64[us, UTC]", name="day")
    return pd.Series(returns, index=index, dtype="float64", name="return")


def _frame(rows: list[tuple], columns: Sequence[str]) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=list(columns))
    for name in columns:
        if name in _TIME_COLUMNS:
            frame[name] = pd.to_datetime(frame[name], utc=True).dt.as_unit("us")
        elif name in _TEXT_COLUMNS:
            frame[name] = frame[name].astype("str")
        else:
            frame[name] = frame[name].astype("float64")
    return frame


def _no_price(s: str, h: pd.Timestamp) -> str:
    return (
        f"{s} is held at {h} but has no traded bar at or before it in this market: the market "
        "must start before the held symbols' last trades"
    )


def _no_prefix(lookback: int, have: int, t: pd.Timestamp) -> str:
    return (
        f"the participation cap needs participation_lookback_hours={lookback} hours of market "
        f"before {t}, but the market holds {have}: load the prefix (or use participation=inf)"
    )


def _iso(t: pd.Timestamp) -> str:
    return aware_utc(t).isoformat()


def _parse_time(value: object) -> pd.Timestamp:
    if not isinstance(value, str):
        raise TypeError(f"a checkpoint time is an ISO string, got {value!r}")
    return aware_utc(pd.Timestamp(value), "checkpoint time")


def _unhex(value: object) -> float:
    if not isinstance(value, str):
        raise TypeError(f"a checkpoint float is a float.hex() string, got {value!r}")
    return float.fromhex(value)


def _mapping(value: object, name: str) -> Mapping:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a mapping, got {type(value).__name__}")
    return value


def _check_state(state: EngineState) -> None:
    """Refuse a state no engine run could have produced."""

    if (
        type(state.halted) is not bool
        or type(state.ruined) is not bool
        or type(state.operational_halt) is not bool
    ):
        raise ValueError("account status must be boolean")
    if not math.isfinite(state.high_water) or state.high_water <= 0:
        raise ValueError("positive high-water mark required")
    if not math.isfinite(state.maximum_drawdown) or not 0 <= state.maximum_drawdown <= 1:
        raise ValueError("invalid maximum drawdown")
    if state.halted != (state.maximum_drawdown >= POLICY.evidence.governor_drawdown):
        raise ValueError("governor checkpoint contradicts its recorded maximum drawdown")
    if not state.holdings and state.cash > state.high_water + 1e-9:
        raise ValueError("flat equity exceeds the recorded high-water mark")
    if not math.isfinite(state.cash):
        raise ValueError(f"cash {state.cash!r} is not finite")
    for s, h in state.holdings.items():
        if not (isinstance(s, str) and s):
            raise ValueError(f"bad holding symbol {s!r}")
        if not (math.isfinite(h.quantity) and h.quantity != 0.0):
            raise ValueError(f"{s}: quantity {h.quantity!r}")
        if h.side not in (1, -1) or (h.quantity > 0.0) != (h.side > 0):
            raise ValueError(f"{s}: side {h.side!r} disagrees with quantity {h.quantity!r}")
        for name in ("stop_price", "entry_price"):
            value = getattr(h, name)
            if not (math.isfinite(value) and value > 0.0):
                raise ValueError(f"{s}: {name} {value!r}")
        if h.held_since > h.entry_time:
            raise ValueError(f"{s}: held since {h.held_since}, after its entry {h.entry_time}")
    for s, p in state.pending.items():
        h = state.holdings.get(s)
        if h is None:
            raise ValueError(f"pending {s} without a holding")
        if not (math.isfinite(p) and p != 0.0) or (p > 0.0) == (h.quantity > 0.0):
            raise ValueError(f"pending {s} {p!r} is not a reduction of {h.quantity!r}")
        if abs(p) > abs(h.quantity):
            raise ValueError(f"pending {s} {p!r} is larger than the holding {h.quantity!r}")
    for s, notice in state.deferred.items():
        if s not in state.holdings:
            raise ValueError(f"deferred delisting close of {s} without a holding")
        if not (isinstance(notice, str) and notice):
            raise ValueError(f"deferred delisting close of {s}: notice id {notice!r}")
    if state.ruined and (state.holdings or state.pending or state.deferred or state.cash != 0.0):
        raise ValueError("a ruined state holds nothing")
