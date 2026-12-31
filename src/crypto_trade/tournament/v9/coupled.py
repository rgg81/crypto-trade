"""One chronological, causal strategy/account loop for every cost scenario and stage."""

from __future__ import annotations

import copy
import dataclasses
import functools
import hashlib
import time
from pathlib import Path

import numpy as np
import pandas as pd

from . import engine, metrics
from .artifacts import atomic_json, canonical, digest
from .broker import _CANCEL_CHECK, run_strategy
from .context import StoreContext
from .policy import POLICY
from .qualification import Scenario
from .sdk.api import Book, BookLimits, Position
from .simulation import load_market
from .training import HostTrainingView
from .unobserved import UnobservedTradeDataError


def record_unobserved_failure(root, error, *, source, store, context):
    """Retain a host-only, immutable failed dependency; it contains no simulated returns."""
    root = Path(root).absolute()
    if root.resolve() != root:
        raise ValueError("unobserved-data receipts require a real private output root")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    body = dict(
        schema="top40-v9-unobserved-execution-failure-v1",
        source_sha256=hashlib.sha256(Path(source).read_bytes()).hexdigest(),
        data=store.id,
        context=context,
        dependency=getattr(error, "evidence", {}),
        cost_multiplier=getattr(error, "cost_multiplier", context.get("cost_multiplier")),
        failure="unobserved_trade_data",
        successful_simulation=False,
    )
    identity = digest(body)
    path = root / (identity + ".json")
    if path.exists():
        if path.is_symlink() or path.read_bytes() != canonical(body):
            raise ValueError("unobserved-data failure receipt changed")
    else:
        atomic_json(path, body)
        path.chmod(0o400)
    error.failure_receipt = identity
    return identity


def _retain_dependency_failure(function):
    @functools.wraps(function)
    def retained(source, store, **kwargs):
        try:
            return function(source, store, **kwargs)
        except UnobservedTradeDataError as error:
            root = kwargs.get("failure_root")
            if root is not None:
                record_unobserved_failure(
                    root,
                    error,
                    source=source,
                    store=store,
                    context=dict(
                        start=str(kwargs["start"]),
                        end=str(kwargs["end"]),
                        cost_multiplier=kwargs["cost_multiplier"],
                        configuration=kwargs["worker"].configuration or {},
                        transform=repr(kwargs.get("transform")),
                    ),
                )
            raise

    return retained


@dataclasses.dataclass
class CoupledResult:
    stream: object
    simulation: engine.SimResult
    measurements: Scenario
    diagnostics: dict
    learned_identity: str
    market: object = None
    checkpoints: dict = dataclasses.field(default_factory=dict)


@_retain_dependency_failure
def run_coupled(
    source,
    store,
    *,
    start,
    end,
    worker,
    cost_multiplier,
    training_start,
    warmup_start,
    horizon_days=7,
    refit_weeks=13,
    state=None,
    prior_decisions=(),
    on_up=None,
    config=None,
    transform=None,
    publication_times=None,
    checkpoint_times=(),
    failure_root=None,
    policy=POLICY,
    decision_at_end=False,
):
    """Never compute future books before the account observations they use.

    Learned state is reconstructed by deterministic replay of prior decisions from the same
    initial account and inputs. Callers must supply that history for continuation; a bare account
    checkpoint cannot initialize an arbitrary learned strategy.
    """
    if cost_multiplier not in (1.0, 2.0, 4.0):  # 4.0: V73's stress floor replay (m is a pure
        raise ValueError("unsupported execution scenario")  # cost scalar; no policy branches on it)
    if type(refit_weeks) is not int or refit_weeks < 1:
        raise ValueError("positive refit period required")
    if state is not None and prior_decisions:
        raise ValueError("replay the full prior path; do not combine it with a learned-state reset")
    if state is not None:
        raise ValueError(
            "continuation requires deterministic replay from the original source freeze"
        )
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    if (
        type(decision_at_end) is not bool
        or decision_at_end
        and (end.weekday() != 0 or end != end.normalize() or end >= store.end)
    ):
        raise ValueError(
            "an end decision requires a Monday cutoff strictly before the store horizon"
        )
    config = config or engine.EngineConfig.from_policy(policy)
    market = load_market(
        store, start, end, list(store.symbols), prefix_hours=config.participation_lookback_hours
    )
    view = store.with_transform(transform) if transform is not None else store
    shift = pd.Timedelta(0) if transform is None or transform.shift is None else transform.shift
    rename = {} if transform is None or transform.rename is None else dict(transform.rename)
    reverse = {new: old for old, new in rename.items()}
    price_scale = 1.0 if transform is None else transform.price_scale
    state = engine.initial_state(start, config)
    opening = state.cash
    recorder = engine.Recorder()
    due, snapshots, fitting = {}, {}, {}
    limits = BookLimits(**dataclasses.asdict(policy.limits))
    mondays = list(
        pd.date_range(
            start,
            end if decision_at_end else end - pd.Timedelta(microseconds=1),
            freq="W-MON",
            unit="us",
        )
    )
    started = time.monotonic()
    cpu_seconds = []
    checkpoints = {}
    requested_checkpoints = {pd.Timestamp(value) for value in checkpoint_times}

    def advance(until):
        while state.time < until:
            check = _CANCEL_CHECK.get()
            if check is not None:
                check()
            k = market.hour_index(state.time)
            if state.time in due:
                engine.rebalance(
                    state,
                    due[state.time],
                    market,
                    k,
                    m=cost_multiplier,
                    config=config,
                    out=recorder,
                )
            engine.step_hour(state, market, k, m=cost_multiplier, config=config, out=recorder)
            if state.time in requested_checkpoints:
                checkpoints[state.time.isoformat()] = state.to_json()

    def context(when, previous):
        if when not in snapshots:
            advance(when)
            eq = recorder.equity[-1][1] if recorder.equity else opening
            positions = []
            k = int(market.hours.searchsorted(when)) - 1
            for symbol, holding in sorted(state.holdings.items()):
                mark = market.last_traded_close(k, market.symbol_index(symbol))
                positions.append(
                    dict(
                        symbol=symbol,
                        quantity=holding.quantity,
                        weight=holding.quantity * mark / eq if eq > 0 else 0.0,
                        stop_price=holding.stop_price,
                        pending=state.pending.get(symbol, 0.0),
                    )
                )
            snapshots[when] = dict(
                asof=when.isoformat(),
                equity=eq,
                cash=state.cash,
                high_water=state.high_water,
                maximum_drawdown=state.maximum_drawdown,
                halted=state.halted or state.operational_halt,
                positions=positions,
            )
        if previous is not None:
            previous = Book(
                tuple(
                    Position(rename.get(p.symbol, p.symbol), p.weight, p.stop)
                    for p in previous.positions
                )
            )
        ctx = StoreContext(
            view,
            when + shift,
            previous_book=previous,
            limits=limits,
            run_seed=policy.runtime.run_seed,
            max_rows=policy.runtime.max_rows_per_request,
        )
        ctx.account_payload = copy.deepcopy(snapshots[when])
        ctx.account_payload["asof"] = (when + shift).isoformat()
        for row in ctx.account_payload["positions"]:
            row["symbol"] = rename.get(row["symbol"], row["symbol"])
            row["quantity"] /= price_scale
            row["pending"] /= price_scale
            row["stop_price"] *= price_scale
        if mondays.index(when) % refit_weeks == 0:
            ctx.training_view = HostTrainingView(
                store,
                fit_time=when,
                training_start=training_start,
                warmup_start=warmup_start,
                horizon_days=horizon_days,
                transform=transform,
                runtime=policy.runtime,
            )
            fitting[when.isoformat()] = ctx.training_view.metadata
        return ctx

    def normalize(week):
        book = (
            None
            if week.book is None
            else Book(
                tuple(
                    Position(reverse.get(p.symbol, p.symbol), p.weight, p.stop)
                    for p in week.book.positions
                )
            )
        )
        when = week.decision_time - shift
        publication = None
        if publication_times is not None:
            value = publication_times.get(when.isoformat())
            if isinstance(value, dict) and value.get("status") == "missed":
                return dataclasses.replace(
                    week,
                    decision_time=when,
                    status="error",
                    book=None,
                    detail="missing actual publication",
                    execution_time=pd.Timestamp(value["recorded_at"]).ceil("h"),
                )
            if value is not None:
                publication = pd.Timestamp(value).ceil("h")
        return dataclasses.replace(week, decision_time=when, book=book, execution_time=publication)

    def decided(week):
        due[engine.execution_time(week, config)] = week

    stream = run_strategy(
        source,
        store,
        mondays,
        limits=limits,
        runtime=policy.runtime,
        worker=worker,
        on_week=decided,
        context_factory=context,
        normalize_week=normalize,
        on_up=on_up,
        require_proc_cpu=True,
        on_decision=lambda _, stats: (
            cpu_seconds.append(stats.cpu_seconds) if stats is not None else None
        ),
    )
    advance(end)
    hourly = recorder.equity_series()
    sim = engine.SimResult(
        hourly,
        engine._daily_returns(hourly, opening, start, end),
        recorder.fills_frame(),
        recorder.events_frame(),
        recorder.positions_frame(),
        state,
        cost_multiplier,
        funding=recorder.funding_frame(),
        exposures=engine._frame(recorder.exposures, engine.EXPOSURE_COLUMNS),
        execution_schedule={
            w.decision_time: engine.execution_time(w, config) for w in stream.weeks
        },
    )
    daily = sim.daily_returns
    turnover, expense = metrics._trading(sim)
    quarters = [float(np.prod(1 + daily.iloc[i : i + 91]) - 1) for i in range(0, len(daily), 91)]
    scenario = Scenario(
        float(np.prod(1 + daily) - 1),
        metrics.cagr(daily),
        state.maximum_drawdown,
        turnover,
        expense,
        metrics.sharpe(daily),
        min(quarters, default=0.0),
        state.halted or state.operational_halt,
        sum(w.status != "valid" for w in stream.weeks),
    )
    fold_reports = []
    for i in range(0, len(daily), 91):
        values = daily.iloc[i : i + 91]
        fold_reports.append(
            dict(
                days=len(values),
                growth=float(np.prod(1 + values) - 1),
                sharpe=metrics.sharpe(values),
            )
        )
    exposures = sim.exposures
    net = (
        exposures.groupby("time")["weight"].sum() if not exposures.empty else pd.Series(dtype=float)
    )
    gross = (
        exposures.assign(absolute=exposures["weight"].abs()).groupby("time")["absolute"].sum()
        if not exposures.empty
        else pd.Series(dtype=float)
    )
    underwater = hourly.to_numpy() < np.maximum.accumulate(np.r_[opening, hourly.to_numpy()])[1:]
    longest = current = 0
    for value in underwater:
        current = current + 1 if value else 0
        longest = max(longest, current)
    diagnostics = dict(
        maximum_underwater_hours=longest,
        net_growth_per_turnover=scenario.growth / turnover if turnover else None,
        total_fill_cost=float(sim.fills["cost"].sum()),
        folds=fold_reports,
        fills=len(sim.fills),
        funding=float(sim.funding["amount"].sum()),
        maximum_realized_net=float(net.abs().max()) if len(net) else 0.0,
        maximum_realized_gross=float(gross.max()) if len(gross) else 0.0,
        fills_by_reason=sim.fills["reason"].value_counts().to_dict(),
        participant_cpu_seconds=float(sum(cpu_seconds)),
        total_wall_seconds=time.monotonic() - started,
        state_continues=True,
    )
    return CoupledResult(
        stream,
        sim,
        scenario,
        diagnostics,
        digest(
            dict(fits=fitting, stream=stream.sha256(), configuration=worker.configuration or {})
        ),
        market,
        checkpoints,
    )
