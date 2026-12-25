"""Exam B: the coins ranked 41 to 80, a second universe on the market of exam A.

The same rule as the top 40 with twice the persistence pool, without the coins that are in the top
40 that week. A book replays on it unchanged; only the ``membership`` table differs from exam A.
"""

from __future__ import annotations

import dataclasses
import functools
from collections.abc import Mapping, Sequence
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.lifecycle import notices_from_frame
from crypto_trade.tournament.v9.policy import POLICY, UniverseRule
from crypto_trade.tournament.v9.snapshot import _freeze, _Panel
from crypto_trade.tournament.v9.store import ARRAYS, TABLES, CausalStore, instant_us
from crypto_trade.tournament.v9.universe import exclusions_for, seasoned_membership

EXAM_B_RULE = dataclasses.replace(POLICY.universe, persistence_rank=120)
_BUCKET_HOURS = 8


def weekly_list(
    store: CausalStore,
    weeks: Sequence[pd.Timestamp],
    *,
    rule: UniverseRule,
    without: Mapping[pd.Timestamp, frozenset[str]] | None = None,
) -> pd.DataFrame:
    """The ``membership`` rows of ``weeks`` under ``rule``, skipping each week's ``without``."""

    buckets = len(store.hours) // _BUCKET_HOURS
    hourly = store.raw_array("bars/quote_volume")[: buckets * _BUCKET_HOURS]
    volume = hourly.reshape(buckets, _BUCKET_HOURS, -1).sum(axis=1)  # NaN unless all 8 hours exist
    rows, cols = np.nonzero(np.isfinite(volume))
    bars = pd.DataFrame(
        {
            "open_time": store.hours[::_BUCKET_HOURS][rows],
            "symbol": pd.array(np.array(store.symbols, dtype=object)[cols], dtype="str"),
            "quote_volume": volume[rows, cols],
        }
    )
    contracts = store.raw_table("contracts")
    pending = exclusions_for(contracts, notices_from_frame(store.raw_table("notices")))
    skipped = without or {}
    return seasoned_membership(
        bars,
        contracts,
        weeks,
        rule=rule,
        exclusions=lambda week: pending(week) | skipped.get(week, frozenset()),
    )


def exam_b_generation(exam_a: Path, out_root: Path) -> str:
    """Freeze exam B of the sealed generation ``exam_a`` into ``out_root``; return its id. The
    price arrays are hard links to exam A's, so both must be on one file system."""

    store = CausalStore.open(Path(exam_a), kind="generation")
    root = store.root.resolve()
    top = store.raw_table("membership")
    members = {week: frozenset(rows) for week, rows in top.groupby("week")["symbol"]}
    tables = {name: store.raw_table(name) for name in TABLES}
    tables["membership"] = weekly_list(store, list(members), rule=EXAM_B_RULE, without=members)
    arrays = {name: functools.partial(np.array, store.raw_array(name)) for name in ARRAYS}
    header = {key: value for key, value in store.manifest.items() if key != "files"}
    header["sources"] = {
        **header["sources"],
        "exam_b": {"exam_a": store.id, "rule": dataclasses.asdict(EXAM_B_RULE)},
    }
    panel = _Panel(
        instant_us(store.start), instant_us(store.end), list(store.symbols), arrays, tables
    )
    reused = {name: root / f"{name}.npy" for name in ARRAYS}
    return _freeze(Path(out_root), panel, header, prefix="", reused_arrays=reused)
