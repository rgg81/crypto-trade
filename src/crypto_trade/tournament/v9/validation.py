"""Synthetic interface checks, without exposing or spending a market-performance result."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pandas as pd

from .broker import run_strategy
from .context import StoreContext
from .policy import POLICY
from .sdk import BookLimits
from .store import CausalStore
from .synthetic import make_fixture_store
from .training import HostTrainingView


def prepare(root):
    # Materialize before starting team clocks. All names/data are organizer-only synthetic data.
    generation = make_fixture_store(
        Path(root), weeks=158, start="2010-01-04", n_symbols=45, seed=731
    )
    return CausalStore.open(generation)


def check(source, configuration, *, store, worker):
    when = store.start + pd.Timedelta(weeks=156)
    limits = BookLimits(**dataclasses.asdict(POLICY.limits))

    def context(t0, previous):
        ctx = StoreContext(store, t0, previous_book=previous, limits=limits, run_seed=7)
        ctx.account_payload = dict(
            asof=t0.isoformat(),
            equity=100000.0,
            cash=100000.0,
            high_water=100000.0,
            maximum_drawdown=0.0,
            halted=False,
            positions=[],
        )
        ctx.training_view = HostTrainingView(
            store,
            fit_time=t0,
            training_start=store.start + pd.Timedelta(weeks=52),
            warmup_start=store.start,
            horizon_days=configuration.get("training", {}).get("horizon_days", 7),
        )
        return ctx

    stream = run_strategy(
        source,
        store,
        [when],
        worker=dataclasses.replace(worker, configuration=configuration),
        limits=limits,
        runtime=POLICY.runtime,
        context_factory=context,
        require_proc_cpu=True,
    )
    observed = stream.weeks[0]
    result = dict(
        interface_check="passed" if observed.status == "valid" else observed.status,
        performance_ticket_spent=False,
        market_performance_exposed=False,
    )
    if observed.status != "valid" and observed.detail:
        # Synthetic exception text helps repair the interface without releasing market traces.
        result["detail"] = observed.detail.splitlines()[-1][:512]
    return result
