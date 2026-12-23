"""Organizer-owned coherent shocks and held-account fault/restart evidence.

These are deterministic interventions, not forecasts or claims that finite stress covers every
future event. Every market run uses one newly frozen store for observations and execution.
"""

from __future__ import annotations

import copy
import dataclasses
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shutil
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.bars import aggregate_8h
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.datasets import SPECS
from crypto_trade.tournament.v9.lifecycle import notices_from_frame
from crypto_trade.tournament.v9.simulation import load_market
from crypto_trade.tournament.v9.snapshot import (
    EXTRA_TABLES,
    _freeze,
    _libraries,
    _Panel,
    validate_table,
)
from crypto_trade.tournament.v9.store import ARRAYS, TABLES, CausalStore, instant_us, verify_root
from crypto_trade.tournament.v9.universe import build_membership
from crypto_trade.tournament.v9.unobserved import (
    CLASSIFICATION,
    MARKER_KEY,
    MARKER_SCHEMA,
    UnobservedTradeDataError,
    intervals_from_manifest,
)

from .paths import private_root
from .runtime import ROOT, require_runtime
from .stress_store import freeze_sparse, open_stress_store, verify_stress_store

EXECUTOR = "top40-v63-coherent-stress-v1"
_FIELDS = {
    "directional_gap": {"at", "log_gap", "symbols"},
    "trend_reversal_whipsaw": {"start", "end", "log_move", "segment_hours", "symbols"},
    "correlation_concentration": {
        "start",
        "end",
        "common_log_move",
        "concentrated_symbol",
        "concentration_log_move",
    },
    "adverse_funding": {"start", "end", "rate_per_8h", "symbols"},
    "execution_liquidity": {
        "start",
        "end",
        "volume_multiplier",
        "bps_multiplier",
        "delay_hours",
        "symbols",
    },
    "lifecycle_universe_exit": {"at", "settlement_at", "symbol", "exit_gap_log"},
    "missing_stale_information": {"at", "hours", "symbol", "fault"},
    "joint_shock_restart": {
        "at",
        "log_gap",
        "rate_per_8h",
        "volume_multiplier",
        "symbols",
        "restart_at",
    },
}


@dataclasses.dataclass(frozen=True)
class StressResult:
    kind: str
    receipt: dict
    checks: dict
    coupled: object = None


def _hour(value):
    stamp = pd.Timestamp(value)
    if (
        pd.isna(stamp)
        or stamp.tzinfo is None
        or str(stamp.tz) != "UTC"
        or stamp != stamp.floor("h")
    ):
        raise ValueError("stress times require explicit UTC whole hours")
    return stamp.as_unit("us")


def _number(value, name, lower, upper, *, nonzero=False):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not lower <= value <= upper
        or (nonzero and value == 0)
    ):
        raise ValueError("invalid stress parameter: " + name)


def validate_stress_spec(specification):
    """The executor identity and exact parameter schema are part of the pre-feedback design."""
    if not isinstance(specification, dict) or set(specification) != {
        "id",
        "family",
        "parameters",
        "maximum_drawdown",
        "maximum_loss",
    }:
        raise ValueError("stress specification fields changed")
    if (
        not isinstance(specification["id"], str)
        or re.fullmatch(r"[A-Za-z0-9_-]+", specification["id"]) is None
    ):
        raise ValueError("stress identity must be a plain artifact name")
    family, parameters = specification["family"], specification["parameters"]
    if family not in _FIELDS or not isinstance(parameters, dict):
        raise ValueError("unknown concrete V14 stress family")
    selected_fields = {
        "missing_stale_information": {"selection", "hours", "fault"},
        "lifecycle_universe_exit": {"selection", "settlement_delay_hours", "exit_gap_log"},
    }
    expected = (
        selected_fields[family]
        if "selection" in parameters and family in selected_fields
        else _FIELDS[family]
    ) | {"executor"}
    if set(parameters) != expected or parameters["executor"] != EXECUTOR:
        raise ValueError("stress requires the trusted executor and its exact concrete parameters")
    if "selection" in parameters:
        selection = parameters["selection"]
        if (
            not isinstance(selection, dict)
            or set(selection) != {"method", "start", "end", "tie_break"}
            or selection["method"] != "first_causal_nonzero_holding"
            or selection["tie_break"] != "symbol_ascending"
            or _hour(selection["start"]) >= _hour(selection["end"])
        ):
            raise ValueError(
                "stress held-symbol selection requires the predeclared causal rule/window"
            )
    for key in ("maximum_drawdown", "maximum_loss"):
        _number(specification[key], key, 0, 1, nonzero=True)
    for key in ("start", "end", "at", "restart_at", "settlement_at"):
        if key in parameters:
            _hour(parameters[key])
    if "start" in parameters and _hour(parameters["start"]) >= _hour(parameters["end"]):
        raise ValueError("stress interval must be increasing and exclusive at end")
    for key in ("restart_at", "settlement_at"):
        if key in parameters and _hour(parameters[key]) <= _hour(parameters["at"]):
            raise ValueError("stress restart/settlement must follow the shock")
    if "symbols" in parameters:
        symbols = parameters["symbols"]
        if (
            not isinstance(symbols, list)
            or not symbols
            or len(set(symbols)) != len(symbols)
            or any(not isinstance(name, str) or not name for name in symbols)
        ):
            raise ValueError("stress symbols must be distinct declared names")
    for key in ("symbol", "concentrated_symbol"):
        if key in parameters and (not isinstance(parameters[key], str) or not parameters[key]):
            raise ValueError("stress requires a declared symbol")
    for key in ("log_gap", "log_move", "common_log_move", "concentration_log_move", "exit_gap_log"):
        if key in parameters:
            _number(parameters[key], key, -2, 2, nonzero=True)
    if "rate_per_8h" in parameters:
        _number(parameters["rate_per_8h"], "rate_per_8h", -0.05, 0.05, nonzero=True)
    if "volume_multiplier" in parameters:
        _number(parameters["volume_multiplier"], "volume_multiplier", 1e-6, 0.999999)
    if "bps_multiplier" in parameters:
        _number(parameters["bps_multiplier"], "bps_multiplier", 1.000001, 100)
    for key in ("hours", "segment_hours", "delay_hours", "settlement_delay_hours"):
        if key in parameters and (
            type(parameters[key]) is not int or not 1 <= parameters[key] <= 168
        ):
            raise ValueError("stress hour counts must be integers from 1 through 168")
    if family == "trend_reversal_whipsaw":
        hours = (_hour(parameters["end"]) - _hour(parameters["start"])) / pd.Timedelta(hours=1)
        if hours < 4 * parameters["segment_hours"]:
            raise ValueError("whipsaw requires at least four complete alternating segments")
    if family == "missing_stale_information" and parameters["fault"] not in (
        "missing_bars",
        "stale_quarantined",
    ):
        raise ValueError("unknown missing-information fault")
    return copy.deepcopy(specification)


def _sorted(name, frame):
    spec = SPECS.get(name) or EXTRA_TABLES[name]
    return validate_table(name, frame.sort_values(list(spec.key)).reset_index(drop=True))


def _table_identity(frame):
    return digest(
        dict(
            columns=list(frame.columns),
            dtypes=[str(kind) for kind in frame.dtypes],
            rows=pd.util.hash_pandas_object(frame, index=False).to_numpy().tobytes().hex(),
        )
    )


def _identity(array):
    return hashlib.sha256(np.ascontiguousarray(array).tobytes()).hexdigest()


def _factor_at(values, store, symbol, timestamps, gap_at=None):
    position = store.symbols.index(symbol)
    offsets = (
        pd.DatetimeIndex(timestamps).as_unit("us").asi8 - instant_us(store.start)
    ) / 3_600_000_000
    if gap_at is not None:
        gap = (gap_at - store.start) / pd.Timedelta(hours=1)
        return np.where(offsets < gap, 1.0, np.exp(values[int(gap), position]))
    return np.exp(np.interp(offsets, np.arange(len(values)), values[:, position]))


def _price_shock(arrays, tables, store, levels, gap_at=None):
    if not np.any(levels):
        return
    old_open, old_close = arrays["bars/open"].copy(), arrays["bars/close"].copy()
    opening, closing = np.exp(levels[:-1]), np.exp(levels[1:])
    if gap_at is not None:
        k = int(store.hours.get_loc(gap_at))
        closing[k - 1] = opening[k - 1]
    changed = (opening != 1) | (closing != 1)
    arrays["bars/open"] *= opening
    arrays["bars/close"] *= closing
    # Keep original wick distances while including both transformed endpoints.
    arrays["bars/high"] = np.where(
        changed,
        np.maximum(arrays["bars/open"], arrays["bars/close"])
        * (arrays["bars/high"] / np.maximum(old_open, old_close)),
        arrays["bars/high"],
    )
    arrays["bars/low"] = np.where(
        changed,
        np.minimum(arrays["bars/open"], arrays["bars/close"])
        * (arrays["bars/low"] / np.minimum(old_open, old_close)),
        arrays["bars/low"],
    )
    midpoint = (arrays["bars/open"] + arrays["bars/close"]) / (old_open + old_close)
    for field in ("volume", "taker_buy_volume"):
        arrays["bars/" + field] /= midpoint
    arrays["oi/oi_value"] *= closing
    for symbol in store.symbols:
        funding = tables["funding"]
        mask = funding["symbol"] == symbol
        funding.loc[mask, "mark_price"] *= _factor_at(
            levels, store, symbol, funding.loc[mask, "funding_time"], gap_at
        )
        minutes = tables["klines_1m_events"]
        mask = minutes["symbol"] == symbol
        times = minutes.loc[mask, "open_time"]
        factor = _factor_at(levels, store, symbol, times, gap_at)
        close_factor = _factor_at(levels, store, symbol, times + pd.Timedelta(minutes=1), gap_at)
        old_open, old_close = minutes.loc[mask, "open"].copy(), minutes.loc[mask, "close"].copy()
        new_open, new_close = old_open * factor, old_close * close_factor
        minutes.loc[mask, "high"] *= np.maximum(new_open, new_close) / np.maximum(
            old_open, old_close
        )
        minutes.loc[mask, "low"] *= np.minimum(new_open, new_close) / np.minimum(
            old_open, old_close
        )
        minutes.loc[mask, "open"], minutes.loc[mask, "close"] = new_open, new_close
        minutes.loc[mask, "volume"] /= (new_open + new_close) / (old_open + old_close)
    # The executable exit quote is exactly the first transformed traded minute, including jitter.
    for index, row in tables["exits"].iterrows():
        minutes = tables["klines_1m_events"]
        candidates = minutes[
            (minutes["notice_id"] == row["notice_id"])
            & (minutes["symbol"] == row["symbol"])
            & (minutes["open_time"] >= row["exit_time"])
            & (minutes["trades"] > 0)
        ]
        tables["exits"].loc[index, "price"] = (
            np.nan if candidates.empty else candidates.iloc[0]["open"]
        )


def _membership(arrays, tables, store, policy):
    """Use the actual maturity, trailing-history, persistence and exclusion rule after shocks."""
    pieces = []
    columns = dict(SPECS["bars_1h"].columns)
    for si, symbol in enumerate(store.symbols):
        rows = np.flatnonzero(arrays["traded"][:, si])
        frame = pd.DataFrame(
            dict(open_time=store.hours[rows], symbol=symbol, source="organizer_v14_stress"),
            index=np.arange(len(rows)),
        )
        for name, kind in columns.items():
            if name in ("open_time", "symbol", "source"):
                continue
            values = arrays["bars/" + name][rows, si]
            frame[name] = (
                np.maximum(1, np.floor(values)).astype("int64") if name == "trades" else values
            )
        for name, kind in columns.items():
            if kind == "str":
                frame[name] = frame[name].astype("str")
        frame["open_time"] = pd.to_datetime(frame.open_time, utc=True).astype("datetime64[us, UTC]")
        buckets = aggregate_8h(frame[list(columns)])
        pieces.append(buckets[["open_time", "symbol", "quote_volume"]])
    bars = pd.concat(pieces, ignore_index=True).sort_values(
        ["symbol", "open_time"], ignore_index=True
    )
    tables["membership"] = build_membership(
        bars,
        tables["contracts"],
        notices_from_frame(tables["notices"]),
        store.weeks,
        rule=policy.universe,
    )


def _delist(arrays, tables, store, parameters, policy):
    symbol, at, settlement = (
        parameters["symbol"],
        _hour(parameters["at"]),
        _hour(parameters["settlement_at"]),
    )
    si, k = store.symbols.index(symbol), int(store.hours.get_loc(at))
    if not arrays["traded"][k, si]:
        raise ValueError("lifecycle stress needs a traded announcement bar")
    notice_id = "v14stress-" + digest(parameters)[:24]
    notice = dict(
        notice_id=notice_id,
        symbol=symbol,
        kind="delisting",
        announced_at=at,
        settlement_at=settlement,
        source="organizer_synthetic_intervention",
        title="Predeclared V14 lifecycle stress",
        url="",
        raw_sha256=digest(parameters),
    )
    frame = pd.DataFrame([notice]).astype(tables["notices"].dtypes.to_dict())
    tables["notices"] = _sorted("notices", pd.concat([tables["notices"], frame], ignore_index=True))
    exit_time = at + pd.Timedelta(minutes=policy.lifecycle.delisting_latency_minutes)
    minute_times = pd.date_range(
        at, at + pd.Timedelta(hours=1), freq="min", inclusive="left", unit="us"
    )
    opens, closes = arrays["bars/open"][k, si], arrays["bars/close"][k, si]
    path = np.exp(np.linspace(np.log(opens), np.log(closes), 61))
    minute_frame = pd.DataFrame(
        dict(
            notice_id=notice_id,
            open_time=minute_times,
            symbol=symbol,
            open=path[:-1],
            high=np.maximum(path[:-1], path[1:]),
            low=np.minimum(path[:-1], path[1:]),
            close=path[1:],
            volume=arrays["bars/volume"][k, si] / 60,
            trades=1,
        )
    )
    minute_frame = minute_frame.astype(tables["klines_1m_events"].dtypes.to_dict())
    tables["klines_1m_events"] = _sorted(
        "klines_1m_events", pd.concat([tables["klines_1m_events"], minute_frame], ignore_index=True)
    )
    fill = minute_frame.loc[minute_frame["open_time"] >= exit_time].iloc[0]
    exit_frame = pd.DataFrame(
        [dict(notice_id=notice_id, symbol=symbol, exit_time=exit_time, price=fill["open"])]
    )
    exit_frame = exit_frame.astype(tables["exits"].dtypes.to_dict())
    tables["exits"] = _sorted("exits", pd.concat([tables["exits"], exit_frame], ignore_index=True))
    after = store.hours >= settlement
    for name in ARRAYS:
        arrays[name][after, si] = False if name == "traded" else np.nan
    for name, column in (("funding", "funding_time"), ("klines_1m_events", "open_time")):
        frame = tables[name]
        tables[name] = frame[
            ~((frame["symbol"] == symbol) & (frame[column] >= settlement))
        ].reset_index(drop=True)
    tables["terminations"] = tables["terminations"][
        tables["terminations"]["symbol"] != symbol
    ].reset_index(drop=True)
    mask = tables["contracts"]["symbol"] == symbol
    tables["contracts"].loc[mask, "last_real_bar"] = settlement - pd.Timedelta(hours=1)
    tables["contracts"].loc[mask, "archive_only"] = True


def build_stressed_store(specification, store, *, root, policy, binding, materialize=False):
    """Freeze actual transformed raw files; no context-only StoreTransform is used."""
    specification = validate_stress_spec(specification)
    if "selection" in specification["parameters"]:
        raise ValueError(
            "resolve the frozen held-symbol rule from the causal baseline before building"
        )
    if materialize and binding["classification"] != "synthetic":
        raise ValueError("dense fault materialization is an organizer fixture comparison only")
    root = private_root(root, synthetic=binding["classification"] == "synthetic")
    if root.exists():
        raise ValueError("a stress generation requires a fresh private root")
    if (
        not isinstance(store, CausalStore)
        or store.kind != "generation"
        or store.transform is not None
    ):
        raise ValueError("stress requires an untransformed immutable generation")
    verify_root(store.root, expected_id=store.id)
    family, p = specification["family"], specification["parameters"]
    symbols = p.get("symbols", [p.get("symbol", p.get("concentrated_symbol"))])
    if not set(symbols) <= set(store.symbols):
        raise ValueError("stress names a symbol outside the frozen store")
    for key in ("start", "at", "restart_at", "settlement_at"):
        if key in p and not store.start < _hour(p[key]) < store.end:
            raise ValueError("stress boundaries must lie inside the frozen coverage")
    if "end" in p and not _hour(p["end"]) <= store.end:
        raise ValueError("stress end exceeds the frozen coverage")
    if "hours" in p and _hour(p["at"]) + pd.Timedelta(hours=p["hours"]) > store.end:
        raise ValueError("fault mask exceeds the frozen coverage")
    arrays = {name: np.array(store.raw_array(name), copy=True) for name in ARRAYS}
    tables = {name: store.raw_table(name).copy(deep=True) for name in TABLES}
    levels = np.zeros((len(store.hours) + 1, len(store.symbols)))
    grid = pd.date_range(store.start, store.end, freq="h", unit="us")
    targets = [store.symbols.index(name) for name in symbols]
    sources = copy.deepcopy(dict(store.manifest["sources"]))
    if family in ("directional_gap", "joint_shock_restart", "lifecycle_universe_exit"):
        levels[np.ix_(grid >= _hour(p["at"]), targets)] = p.get("log_gap", p.get("exit_gap_log"))
    elif family == "trend_reversal_whipsaw":
        elapsed = np.clip(
            (grid - _hour(p["start"])) / pd.Timedelta(hours=1),
            0,
            (_hour(p["end"]) - _hour(p["start"])) / pd.Timedelta(hours=1),
        )
        phase = (elapsed / p["segment_hours"]) % 4
        triangle = np.where(phase <= 1, phase, np.where(phase <= 3, 2 - phase, phase - 4))
        levels[:, targets] = (triangle * p["log_move"])[:, None]
    elif family == "correlation_concentration":
        lo, hi = (int(grid.get_loc(_hour(p[key]))) for key in ("start", "end"))
        fraction = np.linspace(0, 1, hi - lo + 1)
        for si, name in enumerate(store.symbols):
            closes = arrays["bars/close"][lo - 1 : hi, si]
            observed = np.isfinite(closes) & arrays["traded"][lo - 1 : hi, si]
            live = np.flatnonzero(observed)
            if not len(live):
                continue
            first = int(live[0])
            move = p["common_log_move"] + (
                p["concentration_log_move"] if name == p["concentrated_symbol"] else 0
            )
            intervention = np.zeros(len(closes))
            intervention[observed] = (
                np.log(closes[first])
                + (fraction[observed] - fraction[first]) * move
                - np.log(closes[observed])
            )
            # Listings, terminations and absent bars retain their actual observation mask.
            latest = np.maximum.accumulate(np.where(observed, np.arange(len(closes)), -1))
            known = latest >= 0
            intervention[known] = intervention[latest[known]]
            levels[lo : hi + 1, si] = intervention
            levels[hi + 1 :, si] = levels[hi, si]
    gap_at = (
        _hour(p["at"])
        if family in ("directional_gap", "joint_shock_restart", "lifecycle_universe_exit")
        else None
    )
    _price_shock(arrays, tables, store, levels, gap_at)
    if family in ("adverse_funding", "joint_shock_restart"):
        start = _hour(p.get("start", p.get("at")))
        end = _hour(p["end"]) if "end" in p else store.end
        frame = tables["funding"]
        mask = (
            frame["symbol"].isin(symbols)
            & (frame["funding_time"] >= start)
            & (frame["funding_time"] < end)
        )
        if not mask.any():
            raise ValueError("funding stress changed no actual funding events")
        frame.loc[mask, "rate"] = p["rate_per_8h"] * frame.loc[mask, "interval_hours"] / 8
    if family in ("execution_liquidity", "joint_shock_restart"):
        start = _hour(p.get("start", p.get("at")))
        end = _hour(p["end"]) if "end" in p else store.end
        rows = (store.hours >= start) & (store.hours < end)
        for field in (
            "volume",
            "quote_volume",
            "taker_buy_volume",
            "taker_buy_quote_volume",
            "trades",
        ):
            arrays["bars/" + field][np.ix_(rows, targets)] *= p["volume_multiplier"]
        minutes = tables["klines_1m_events"]
        mask = (
            minutes["symbol"].isin(symbols)
            & (minutes["open_time"] >= start)
            & (minutes["open_time"] < end)
        )
        minutes.loc[mask, "volume"] *= p["volume_multiplier"]
        original = minutes.loc[mask, "trades"]
        minutes.loc[mask, "trades"] = np.where(
            original > 0, np.maximum(1, np.floor(original * p["volume_multiplier"])), 0
        ).astype("int64")
    if family == "lifecycle_universe_exit":
        _delist(arrays, tables, store, p, policy)
    if family == "missing_stale_information":
        at, stop = _hour(p["at"]), _hour(p["at"]) + pd.Timedelta(hours=p["hours"])
        rows, si = (store.hours >= at) & (store.hours < stop), store.symbols.index(p["symbol"])
        for name in ARRAYS:
            arrays[name][rows, si] = False if name == "traded" else np.nan
        minutes = tables["klines_1m_events"]
        mask = (
            (minutes["symbol"] == p["symbol"])
            & (minutes["open_time"] >= at)
            & (minutes["open_time"] < stop)
        )
        tables["klines_1m_events"] = minutes[~mask].reset_index(drop=True)
        existing = list(intervals_from_manifest(store.manifest))
        existing.append(
            dict(
                symbol=p["symbol"],
                start=at.isoformat(),
                end=stop.isoformat(),
                active_end=stop.isoformat(),
            )
        )
        sources[MARKER_KEY] = dict(
            schema=MARKER_SCHEMA,
            classification=CLASSIFICATION,
            fresh_holdout_eligible=False,
            receipt_sha256=digest(specification),
            scope="generation",
            intervals=sorted(existing, key=lambda row: (row["symbol"], row["start"])),
        )
    _membership(arrays, tables, store, policy)
    for name in tables:
        tables[name] = _sorted(name, tables[name])
    traded = arrays["traded"]
    o, h, low, c = (arrays["bars/" + name] for name in ("open", "high", "low", "close"))
    if not (
        (
            np.isfinite(o)
            & np.isfinite(h)
            & np.isfinite(low)
            & np.isfinite(c)
            & (low > 0)
            & (low <= o)
            & (low <= c)
            & (o <= h)
            & (c <= h)
        )
        | ~traded
    ).all():
        raise ValueError("stressed OHLC domain is incoherent")
    changes = {}
    for name in ARRAYS:
        old, new = _identity(store.raw_array(name)), _identity(arrays[name])
        if old != new:
            changes[name] = dict(before=old, after=new)
    for name in TABLES:
        old, new = _table_identity(store.raw_table(name)), _table_identity(tables[name])
        if old != new:
            changes[name] = dict(before=old, after=new)
    if not changes:
        raise ValueError("stress transformed no executable observations")
    transformation = dict(
        executor=EXECUTOR,
        specification=specification,
        changes=changes,
        log_price_multiplier_sha256=_identity(levels),
        original_data=store.id,
        market_context=dict(
            data=binding["data"], design=binding["design"], classification=binding["classification"]
        ),
    )
    if family == "correlation_concentration":
        transformation["observation_rule"] = (
            "first traded close in each symbol's shock window prefix; preserve missingness"
        )
    sources["v14_stress"] = dict(identity=digest(transformation), **transformation)
    header = {
        key: copy.deepcopy(value)
        for key, value in dict(store.manifest).items()
        if key not in ("files", "sources", "libraries", "policy_sha256")
    }
    header.update(
        sources=sources,
        libraries=_libraries(),
        policy_sha256=digest(
            dict(
                universe=dataclasses.asdict(policy.universe),
                lifecycle=dataclasses.asdict(policy.lifecycle),
            )
        ),
    )
    panel = _Panel(
        instant_us(store.start),
        instant_us(store.end),
        list(store.symbols),
        {name: (lambda name=name: arrays[name]) for name in ARRAYS},
        tables,
        copy.deepcopy(dict(store.manifest["dropped"])),
    )
    root.mkdir(parents=True, mode=0o700)
    reused_arrays = {}
    if binding["classification"] == "actual_executed":
        from crypto_trade.tournament.v9.data_repository import repo_root

        private_root(store.root, synthetic=False)
        if not (store.root.is_relative_to(ROOT / "data/top40v63") or store.root.is_relative_to(repo_root())):
            raise ValueError("shared arrays require this edition's data base or shared data repository")
        reused_arrays = {
            name: store.root / (name + ".npy")
            for name in ARRAYS
            if name not in changes
            and (store.root / (name + ".npy")).is_file()
            and not ((store.root / (name + ".npy")).stat().st_mode & 0o222)
        }
    if family in ("missing_stale_information", "lifecycle_universe_exit") and not materialize:
        stressed = freeze_sparse(
            root,
            store,
            arrays,
            tables,
            header,
            classification=binding["classification"],
            changed_arrays=set(changes) & set(ARRAYS),
            changed_tables=set(changes) & set(TABLES),
        )
    else:
        identity = _freeze(root, panel, header, prefix="", reused_arrays=reused_arrays)
        stressed = CausalStore.open(root / identity)
    load_market(
        stressed,
        store.start + pd.Timedelta(hours=24),
        store.end,
        list(store.symbols),
        prefix_hours=24,
    )
    return stressed, dict(
        identity=digest(transformation),
        changes=changes,
        log_price_multiplier_sha256=_identity(levels),
        domain_checks=dict(
            finite_positive_traded_ohlc=True, canonical_tables=True, coherent_executable_market=True
        ),
    )


def _cached_intervention(generation, specification, store, policy, binding):
    frozen = open_stress_store(generation, expected_id=generation.name)
    proof = copy.deepcopy(frozen.manifest["sources"]["v14_stress"])
    identity = proof.pop("identity")
    expected_context = {key: binding[key] for key in ("data", "design", "classification")}
    expected_policy = digest(
        dict(
            universe=dataclasses.asdict(policy.universe),
            lifecycle=dataclasses.asdict(policy.lifecycle),
        )
    )
    if (
        digest(proof) != identity
        or proof["executor"] != EXECUTOR
        or proof["specification"] != specification
        or proof["original_data"] != store.id
        or proof["market_context"] != expected_context
        or frozen.manifest["policy_sha256"] != expected_policy
    ):
        raise ValueError("cached intervention differs from its frozen data, scenario or policy")
    for name in TABLES:
        validate_table(name, frozen.raw_table(name))
    load_market(
        frozen,
        store.start + pd.Timedelta(hours=24),
        store.end,
        list(store.symbols),
        prefix_hours=24,
    )
    return frozen, dict(
        identity=identity,
        changes=proof["changes"],
        log_price_multiplier_sha256=proof["log_price_multiplier_sha256"],
        domain_checks=dict(
            finite_positive_traded_ohlc=True, canonical_tables=True, coherent_executable_market=True
        ),
    )


def cached_stressed_store(specification, store, *, root, policy, binding):
    """Cache only immutable market interventions; accounts and learned states remain per run."""
    from .qualification import implementation_identity

    root = private_root(root, synthetic=binding["classification"] == "synthetic")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = digest(
        dict(
            data=store.id,
            specification=specification,
            universe=dataclasses.asdict(policy.universe),
            lifecycle=dataclasses.asdict(policy.lifecycle),
            market_context=dict(design=binding["design"], classification=binding["classification"]),
            implementation=implementation_identity(),
        )
    )
    lock = root / (key + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "a") as held:
        if os.fstat(held.fileno()).st_nlink != 1:
            raise ValueError("stress cache locks cannot be aliased")
        fcntl.flock(held, fcntl.LOCK_EX)
        receipt_path = root / (key + ".json")
        if receipt_path.exists():
            if receipt_path.resolve() != receipt_path or receipt_path.stat().st_nlink != 1:
                raise ValueError("stress cache receipt cannot be aliased")
            record = json.loads(receipt_path.read_text())
            if record["key"] != key:
                raise ValueError("stress cache identity changed")
            generation = private_root(
                record["generation"], synthetic=binding["classification"] == "synthetic"
            )
            if generation.parent != root / key or generation.name != record["identity"]:
                raise ValueError("stress cache receipt points outside its original build")
            frozen, transformation = _cached_intervention(
                generation, specification, store, policy, binding
            )
            if record["transformation"] != transformation:
                raise ValueError("stress cache transformation receipt changed")
            return frozen, record["transformation"]
        started_path = root / (key + ".started.json")
        if not started_path.exists():
            atomic_json(
                started_path,
                dict(
                    key=key,
                    data=store.id,
                    started_at=pd.Timestamp.now(tz="UTC").isoformat(),
                    original_start_unknown=(root / key).exists(),
                ),
            )
            started_path.chmod(0o400)
        elif (
            started_path.resolve() != started_path
            or started_path.stat().st_nlink != 1
            or json.loads(started_path.read_text())["key"] != key
        ):
            raise ValueError("original stress cache attempt changed")
        if (root / key).exists():
            if (root / key).resolve() != root / key:
                raise ValueError("stress cache build root cannot be aliased")
            completed = [
                path
                for path in (root / key).iterdir()
                if re.fullmatch(r"[0-9a-f]{64}", path.name) and (path / "manifest.json").is_file()
            ]
            if len(completed) > 1:
                raise ValueError("stress cache attempt published more than one generation")
            if completed:
                frozen, transformation = _cached_intervention(
                    completed[0], specification, store, policy, binding
                )
                atomic_json(
                    receipt_path,
                    dict(
                        key=key,
                        generation=str(frozen.root),
                        identity=frozen.id,
                        transformation=transformation,
                    ),
                )
                receipt_path.chmod(0o400)
                return frozen, transformation
            archived = root / (key + ".incomplete-" + secrets.token_hex(8))
            os.rename(root / key, archived)
            atomic_json(
                root / (archived.name + ".json"),
                dict(
                    key=key,
                    archived=str(archived),
                    original_attempt_sha256=hashlib.sha256(started_path.read_bytes()).hexdigest(),
                    recovered_at=pd.Timestamp.now(tz="UTC").isoformat(),
                    original_clock_preserved=True,
                ),
            )
        disk = shutil.disk_usage(root)
        source_bytes = sum(item["bytes"] for item in store.manifest["files"].values())
        if disk.free < source_bytes + 5 * 1024**3:
            raise ValueError("insufficient V14 cache space for one bounded build and 5 GiB reserve")
        frozen, transformation = build_stressed_store(
            specification, store, root=root / key, policy=policy, binding=binding
        )
        atomic_json(
            receipt_path,
            dict(
                key=key,
                generation=str(frozen.root),
                identity=frozen.id,
                transformation=transformation,
            ),
        )
        receipt_path.chmod(0o400)
        return frozen, transformation


def _prefix_checks(prefix, replay, at):
    checks = {}
    for name in (
        "hourly_equity",
        "daily_returns",
        "fills",
        "funding",
        "events",
        "weekly_positions",
        "exposures",
    ):
        old, new = getattr(prefix.simulation, name), getattr(replay.simulation, name)
        checks[name] = len(new) >= len(old) and old.equals(new.iloc[: len(old)])
    old_books = prefix.stream.to_frame()
    checks["books"] = old_books.equals(replay.stream.to_frame().iloc[: len(old_books)])
    checks["complete_account_at_restart"] = (
        replay.checkpoints.get(at.isoformat()) == prefix.simulation.final_state.to_json()
    )
    return checks


def _run(source, store, arguments, **overrides):
    return run_coupled(
        source,
        store,
        **{
            key: value
            for key, value in (arguments | overrides).items()
            if key not in ("source", "store")
        },
    )


def _resolve_selection(specification, arguments, baseline):
    parameters = specification["parameters"]
    if "selection" not in parameters:
        return specification, None
    if baseline is None:
        baseline = _run(
            arguments["source"], arguments["store"], arguments | dict(cost_multiplier=2.0)
        )
    if baseline.simulation.cost_multiplier != 2.0:
        raise ValueError("held-symbol selection requires the frozen doubled-cost baseline")
    selection = parameters["selection"]
    start, end = _hour(selection["start"]), _hour(selection["end"])
    if start < _hour(arguments["start"]) or end > _hour(arguments["end"]):
        raise ValueError(
            "the frozen held-symbol selection window exceeds this executed training path"
        )
    exposures = baseline.simulation.exposures
    eligible = exposures.loc[
        (exposures.time >= start) & (exposures.time < end) & (exposures.weight.abs() > 1e-12)
    ]
    eligible = eligible.sort_values(["time", "symbol"], kind="stable")
    proof = dict(
        rule=selection,
        baseline_cost_multiplier=2.0,
        baseline_exposure_sha256=hashlib.sha256(exposures.to_csv().encode()).hexdigest(),
        selection_uses_profit=False,
    )
    if eligible.empty:
        return None, proof
    chosen = eligible.iloc[0]
    resolved = copy.deepcopy(specification)
    fields = resolved["parameters"]
    fields.pop("selection")
    fields.update(at=chosen.time.isoformat(), symbol=chosen.symbol)
    if specification["family"] == "lifecycle_universe_exit":
        fields["settlement_at"] = (
            chosen.time + pd.Timedelta(hours=fields.pop("settlement_delay_hours"))
        ).isoformat()
    proof.update(resolved_symbol=chosen.symbol, resolved_at=chosen.time.isoformat())
    return validate_stress_spec(resolved), proof


def execute_stress(
    specification,
    arguments,
    *,
    root,
    binding,
    cache_root=None,
    baseline=None,
    invalid_share=0.0,
):
    """Execute the fixed registry; arbitrary host callbacks cannot assert a passing shock."""
    require_runtime()
    from .generalization import invalid_decisions_allowed

    specification = validate_stress_spec(specification)
    root = private_root(root, synthetic=binding["classification"] == "synthetic")
    if root.exists():
        raise ValueError("stress attempts cannot overwrite an earlier clock or receipt")
    root.mkdir(parents=True, mode=0o700)
    source, store = Path(arguments["source"]), arguments["store"]
    if (
        hashlib.sha256(source.read_bytes()).hexdigest() != binding["source"]
        or store.id != binding["data"]
    ):
        raise ValueError("stress source or data differs from frozen binding")
    if (
        arguments["worker"].configuration is None
        or digest(arguments["worker"].configuration) != binding["configuration"]
    ):
        raise ValueError("stress configuration differs from frozen binding")
    if "policy" not in arguments:
        raise ValueError("stress requires the explicit V14 execution policy")
    declared = specification
    specification, selection = _resolve_selection(specification, arguments, baseline)
    if specification is None:
        body = dict(
            schema=EXECUTOR,
            binding=binding,
            specification=declared,
            selection=selection,
            kind="not_run",
            status="not_run",
            checks={},
            reason="no causal held-symbol dependency in the declared window",
        )
        atomic_json(root / "receipt.json", body)
        return StressResult("not_run", body, {})
    p, family = specification["parameters"], specification["family"]
    start, end = _hour(arguments["start"]), _hour(arguments["end"])
    if any(
        key in p and not start < _hour(p[key]) < end
        for key in ("at", "start", "restart_at", "settlement_at")
    ):
        raise ValueError("stress must be exercised strictly inside the executed account period")
    body = dict(
        schema=EXECUTOR,
        binding=binding,
        specification=declared,
        resolved_specification=specification,
        selection=selection,
        implementation=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        started_at=pd.Timestamp.now(tz="UTC").isoformat(),
        period=dict(start=start.isoformat(), end=end.isoformat()),
        end_exclusive=True,
        evidence_class=binding["classification"],
        profit_required=False,
    )
    atomic_json(root / "started.json", body)
    coupled, checks, kind = None, {}, "not_run"
    try:
        if selection is not None:
            selected_prefix = _run(
                source, store, arguments, end=_hour(p["at"]), checkpoint_times=[_hour(p["at"])]
            )
            if p["symbol"] not in selected_prefix.simulation.final_state.holdings:
                raise ValueError(
                    "causal held-symbol selection disagreed with its deterministic prefix replay"
                )
            body["selection"]["protected_prefault_account"] = (
                selected_prefix.simulation.final_state.to_json()
            )
        if cache_root is None:
            stressed, transformation = build_stressed_store(
                specification,
                store,
                root=root / "generation",
                policy=arguments["policy"],
                binding=binding,
            )
        else:
            stressed, transformation = cached_stressed_store(
                specification, store, root=cache_root, policy=arguments["policy"], binding=binding
            )
        body.update(
            transformation=transformation,
            stressed_data=stressed.id,
            manifest=dict(path=str(stressed.root / "manifest.json"), sha256=stressed.id),
            shared_market_cache=cache_root is not None,
        )
        run_arguments = dict(arguments)
        if family == "execution_liquidity":
            config = arguments["config"]
            run_arguments["config"] = dataclasses.replace(
                config,
                fee_bps=config.fee_bps * p["bps_multiplier"],
                slippage_bps=config.slippage_bps * p["bps_multiplier"],
                stop_extra_bps=config.stop_extra_bps * p["bps_multiplier"],
                delisting_extra_bps=config.delisting_extra_bps * p["bps_multiplier"],
                execution_delay_hours=config.execution_delay_hours + p["delay_hours"],
            )
        body["effective_engine_config"] = dataclasses.asdict(run_arguments["config"])
        if family == "missing_stale_information":
            at = _hour(p["at"])
            prefix = _run(source, store, run_arguments, end=at, checkpoint_times=[at])
            protected = prefix.simulation.final_state.to_json()
            body["protected_account"] = protected
            if p["symbol"] not in prefix.simulation.final_state.holdings:
                body["reason"] = "declared invalid dependency did not affect a held symbol"
            else:
                try:
                    _run(source, stressed, run_arguments)
                except UnobservedTradeDataError as error:
                    evidence = getattr(error, "evidence", {})
                    before = evidence.get("account_before_action", {})
                    state = prefix.simulation.final_state
                    checks.update(
                        refused_invalid_information=True,
                        complete_account_restored=evidence.get("complete_account_before_action")
                        == evidence.get("complete_account_after_action")
                        and evidence.get("complete_account_before_action", {}).get("account")
                        == protected,
                        original_account_time_preserved=before.get("time")
                        == state.time.isoformat(),
                        original_cash_preserved=before.get("cash") == state.cash,
                        held_quantities_preserved=before.get("holdings")
                        == {
                            symbol: dict(
                                quantity=holding.quantity, held_since=holding.held_since.isoformat()
                            )
                            for symbol, holding in sorted(state.holdings.items())
                        },
                        pending_preserved=before.get("pending") == state.pending,
                        deferred_preserved=before.get("deferred") == state.deferred,
                    )
                    recovered = _run(
                        source,
                        store,
                        run_arguments,
                        checkpoint_times=sorted(set(run_arguments["checkpoint_times"]) | {at}),
                    )
                    checks.update(_prefix_checks(prefix, recovered, at))
                    body["failure"] = dict(
                        type=type(error).__name__,
                        dependency=evidence,
                        receipt=getattr(error, "failure_receipt", None),
                    )
                    body["recovery"] = dict(
                        canonical_method="deterministic replay from original frozen origin",
                        restored_account=recovered.checkpoints[at.isoformat()],
                        original_exclusive_end=end.isoformat(),
                    )
                    kind = "fault_refusal"
                else:
                    body["reason"] = (
                        "declared fault did not trigger a protected execution dependency"
                    )
        elif family == "joint_shock_restart":
            at = _hour(p["restart_at"])
            prefix = _run(source, stressed, run_arguments, end=at, checkpoint_times=[at])
            body["protected_account"] = prefix.simulation.final_state.to_json()
            body["open_holdings_at_fixed_restart"] = len(prefix.simulation.final_state.holdings)
            coupled = _run(
                source,
                stressed,
                run_arguments,
                checkpoint_times=sorted(set(run_arguments["checkpoint_times"]) | {at}),
            )
            checks.update(_prefix_checks(prefix, coupled, at))
            body["recovery"] = dict(
                canonical_method="deterministic replay from original frozen origin",
                restored_account=coupled.checkpoints[at.isoformat()],
                held_dependency_coverage="separately required fault and lifecycle selectors",
            )
            kind = "market_run"
        else:
            coupled = _run(source, stressed, run_arguments)
            kind = "market_run"
        if coupled is not None:
            checks.update(
                valid_decisions=invalid_decisions_allowed(
                    sum(week.status != "valid" for week in coupled.stream.weeks),
                    {"maximum_invalid_decision_share": invalid_share},
                    decisions=len(coupled.stream.weeks),
                ),
                operational_state_preserved=not coupled.simulation.final_state.operational_halt,
                account_not_ruined=not coupled.simulation.final_state.ruined,
            )
        checks.update(
            transformation_applied=bool(transformation["changes"]),
            shared_immutable_observation_execution_store=True,
        )
        verify_root(store.root, expected_id=store.id)
        verify_stress_store(stressed.root, expected_id=stressed.id)
        if hashlib.sha256(source.read_bytes()).hexdigest() != binding["source"]:
            raise ValueError("stress mutated the frozen source")
        body.update(
            kind=kind,
            checks=checks,
            completed_at=pd.Timestamp.now(tz="UTC").isoformat(),
            status="not_run"
            if kind == "not_run"
            else "passed"
            if all(checks.values())
            else "failed",
        )
        body["identity"] = digest(body)
        atomic_json(root / "receipt.json", body)
        (root / "receipt.json").chmod(0o400)
        return StressResult(kind, body, checks, coupled)
    except BaseException as error:
        atomic_json(
            root / "failed.json",
            dict(
                schema=EXECUTOR,
                binding=binding,
                specification=specification,
                error_type=type(error).__name__,
                original_clock_preserved=True,
                successful_simulation=False,
            ),
        )
        raise


def fixture_stresses(start, end, symbols):
    """Short organizer-only shocks; these severities are not production calibration."""
    start, end = _hour(start), _hour(end)
    at = start + pd.Timedelta(days=1)
    stop = min(end - pd.Timedelta(hours=1), at + pd.Timedelta(hours=48))
    shared = dict(executor=EXECUTOR)
    parameters = {
        "directional_gap": dict(at=at.isoformat(), log_gap=-0.12, symbols=list(symbols)),
        "trend_reversal_whipsaw": dict(
            start=at.isoformat(),
            end=stop.isoformat(),
            log_move=0.08,
            segment_hours=2,
            symbols=list(symbols),
        ),
        "correlation_concentration": dict(
            start=at.isoformat(),
            end=stop.isoformat(),
            common_log_move=-0.08,
            concentrated_symbol=symbols[0],
            concentration_log_move=-0.08,
        ),
        "adverse_funding": dict(
            start=at.isoformat(), end=stop.isoformat(), rate_per_8h=0.0035, symbols=list(symbols)
        ),
        "execution_liquidity": dict(
            start=at.isoformat(),
            end=stop.isoformat(),
            volume_multiplier=0.008,
            bps_multiplier=3.0,
            delay_hours=2,
            symbols=list(symbols),
        ),
        "lifecycle_universe_exit": dict(
            at=at.isoformat(),
            settlement_at=(at + pd.Timedelta(hours=24)).isoformat(),
            symbol=symbols[0],
            exit_gap_log=-0.12,
        ),
        "missing_stale_information": dict(
            at=at.isoformat(), hours=8, symbol=symbols[0], fault="missing_bars"
        ),
        "joint_shock_restart": dict(
            at=at.isoformat(),
            log_gap=-0.12,
            rate_per_8h=0.0035,
            volume_multiplier=0.008,
            symbols=list(symbols),
            restart_at=(at + pd.Timedelta(hours=2)).isoformat(),
        ),
    }
    return [
        dict(
            id=family,
            family=family,
            parameters=shared | parameters[family],
            maximum_drawdown=0.15,
            maximum_loss=0.15,
        )
        for family in _FIELDS
    ]