#!/usr/bin/env python3
"""Market-Condition, Unseen-Crisis & Parameter-Plateau Stress Lab (strictly training-mount only).

Built exclusively from the clipped training mount (``/work/data/training``) and deterministic
synthetic market-regime transformations. Never accesses future data or host state.

Participants run this directly inside ``/work/lane`` to test any candidate strategy across:
  1. Engine-aligned 8-fold chronological IS walk-forward (1x & 2x costs, stops, funding,
     3h execution delay, participation caps, 15% drawdown governor, and equal-weight ablation).
  2. Historical crash / rally / chop sub-windows inside the training period.
  3. Nineteen synthetic unseen market conditions and tail disasters in five classes:
     - ``synth_prolonged_bear``       Multi-quarter grinding bear market (-55%/yr drift, neg funding)
     - ``synth_flash_crash_cascade``  Two acute -28%/-32% gap crashes with -50% alt cascades
     - ``synth_whipsaw_v_reversal``   Violent -30% -> +55% -> -25% -> +35% V-bottom whipsaw
     - ``synth_extended_chop``        6-month trend-compressed, noise-amplified sideways chop
     - ``synth_funding_squeeze``      Inverted extreme funding (-2.5x) + short-squeeze bursts
     - ``synth_liquidity_crunch_3x``  0.25x liquidity drought + 3x costs + 6h execution delay
     - ``synth_mirrored_bear_tape``   Sign-flipped common market factor (tests directional neutrality)
     - ``synth_delisting_and_stale``  -40% single-name delisting shocks + 24h stale/NaN bar outages
  4. Parameter-neighbor plateau stability (``--plateau``: +-20% perturbation per numeric parameter).

Usage:
    python /work/kit/stress_lab.py /work/lane --fast
    python /work/kit/stress_lab.py /work/lane --full --plateau
    python /work/kit/stress_lab.py /work/lane --crisis-only --json /work/lane/stress_report.json
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import importlib.util
import json
import math
import os
import sys
import time
import zlib
from pathlib import Path

import numpy as np
import pandas as pd

KIT_ROOT = Path(__file__).resolve().parent
if str(KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(KIT_ROOT))

from t14data import BAR_FIELDS, TrainingData
from t62sdk import Book, BookLimits, Member, validate_book

LIMITS_V62 = BookLimits(
    min_positions=0,
    max_positions=40,
    min_abs_weight=1e-4,
    max_abs_weight=0.15,
    gross=1.0,
    min_stop=0.03,
    max_stop=0.18,
)

BASE_FEE_BPS = 5.0
BASE_SLIP_BPS = 2.5
GOVERNOR_DD = 0.15

CRISIS_SCENARIOS = (
    "synth_prolonged_bear",
    "synth_flash_crash_cascade",
    "synth_whipsaw_v_reversal",
    "synth_extended_chop",
    "synth_funding_squeeze",
    "synth_liquidity_crunch_3x",
    "synth_mirrored_bear_tape",
    "synth_delisting_and_stale",
    "synth_single_name_implosion",
    "synth_multi_name_cascade",
    "synth_grinding_altcoin_winter",
    "synth_carry_unwind_stagflation",
    "synth_dominance_rotation",
    "synth_real_episode_splice",
    "synth_deadcat_grind",
    "synth_funding_compression",
    "synth_correlation_spike",
    "synth_vol_scaling_half",
    "synth_vol_scaling_double",
)

# Regime classes the ladder must cover; passing one class says nothing about the next,
# so every class is judged separately on your own lane.
CRISIS_CLASSES = {
    "event_shock": ("synth_flash_crash_cascade", "synth_single_name_implosion",
                    "synth_multi_name_cascade", "synth_delisting_and_stale",
                    "synth_funding_squeeze", "synth_real_episode_splice"),
    "regime_length": ("synth_prolonged_bear", "synth_grinding_altcoin_winter",
                      "synth_carry_unwind_stagflation", "synth_mirrored_bear_tape",
                      "synth_deadcat_grind"),
    "path_structure": ("synth_whipsaw_v_reversal", "synth_extended_chop",
                       "synth_dominance_rotation"),
    "market_microstructure": ("synth_liquidity_crunch_3x",),
    # V63-B3: window-independent scale/sign symmetry transforms.
    "generic_symmetric": (
        "synth_funding_compression", "synth_correlation_spike",
        "synth_vol_scaling_half", "synth_vol_scaling_double",
    ),
}


# P6 synthetic rally suite: the missing half of the frontier. Rally tapes are NOT
# judged on survival — they are judged on PARTICIPATION (capture of basket upside net of 2x costs).
RALLY_SCENARIOS = (
    "synth_broad_momentum_rally",
    "synth_v_reversal_rebound",
    "synth_alt_season_rotation",
    "synth_liquidity_refill_bull",
)

RALLY_CLASSES = {
    "breadth_grind": ("synth_broad_momentum_rally", "synth_liquidity_refill_bull"),
    "v_reversal": ("synth_v_reversal_rebound",),
    "rotation": ("synth_alt_season_rotation",),
}

RALLY_SET = frozenset(RALLY_SCENARIOS)

# Bear tapes carrying the grinding-bear signature (dead-cat sequence) get the P3 block-sign teeth.
BEAR_SIGN_TAPES = (
    "synth_prolonged_bear",
    "synth_mirrored_bear_tape",
    "synth_grinding_altcoin_winter",
    "synth_deadcat_grind",
)


@dataclasses.dataclass
class _LabAccount:
    equity: float = 100_000.0
    high_water: float = 100_000.0
    cash: float = 100_000.0
    positions: tuple = ()
    halted: bool = False
    drawdown: float = 0.0
    maximum_drawdown: float = 0.0


class _MarketTape:
    """In-memory columnar hourly market tape strictly backed by TrainingData arrays."""

    def __init__(
        self,
        hours: pd.DatetimeIndex,
        symbols: tuple[str, ...],
        arrays: dict[str, np.ndarray],
        funding_df: pd.DataFrame,
        membership_df: pd.DataFrame,
        notices_df: pd.DataFrame,
    ):
        self.hours = hours
        self.symbols = symbols
        self.sym_to_col = {s: i for i, s in enumerate(symbols)}
        self.arrays = arrays  # field -> float64 ndarray (H, S)
        self.hour_to_idx = {ts: i for i, ts in enumerate(hours)}
        self.funding_df = funding_df
        self.membership_df = membership_df
        self.notices_df = notices_df

        # Pre-index weekly universe membership by Monday UTC Timestamp
        self.universe_by_week: dict[pd.Timestamp, tuple[Member, ...]] = {}
        if len(membership_df):
            mf = membership_df.copy()
            mf["week"] = pd.to_datetime(mf["week"], utc=True)
            for wk, grp in mf.groupby("week"):
                grp_s = grp.sort_values("rank")
                self.universe_by_week[pd.Timestamp(wk)] = tuple(
                    Member(
                        symbol=str(row.symbol),
                        rank=int(row.rank),
                        median_quote_volume=float(row.median_quote_volume),
                    )
                    for row in grp_s.itertuples(index=False)
                    if str(row.symbol) in self.sym_to_col
                )

        # Pre-pivot funding rates into dense (H, S) array for fast hourly simulation
        self.funding_matrix = np.zeros((len(hours), len(symbols)), dtype=np.float64)
        if len(funding_df):
            ff = funding_df
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            sym_idx = ff["symbol"].map(self.sym_to_col)
            hr_idx = ft.map(self.hour_to_idx)
            valid = sym_idx.notna() & hr_idx.notna() & ff["rate"].notna()
            if valid.any():
                hi = hr_idx[valid].to_numpy(dtype=np.int64)
                si = sym_idx[valid].to_numpy(dtype=np.int64)
                rt = ff.loc[valid, "rate"].to_numpy(dtype=np.float64)
                np.add.at(self.funding_matrix, (hi, si), rt)

        # Pre-sort funding_df by funding_time for fast searchsorted context slicing
        if len(funding_df):
            ff_sorted = funding_df.copy()
            ff_sorted["funding_time"] = pd.to_datetime(ff_sorted["funding_time"], utc=True)
            ff_sorted = ff_sorted.sort_values("funding_time").reset_index(drop=True)
            self._fund_sorted = ff_sorted
            self._fund_ts = ff_sorted["funding_time"].astype("int64").to_numpy()
        else:
            self._fund_sorted = pd.DataFrame(
                columns=["funding_time", "symbol", "rate", "mark_price", "interval_hours"]
            )
            self._fund_ts = np.empty(0, dtype=np.int64)

        self._mem_sorted = membership_df.copy()
        if len(self._mem_sorted):
            self._mem_sorted["week"] = pd.to_datetime(self._mem_sorted["week"], utc=True)

        self._not_sorted = notices_df.copy()
        if len(self._not_sorted) and "announced_at" in self._not_sorted.columns:
            self._not_sorted["announced_at"] = pd.to_datetime(self._not_sorted["announced_at"], utc=True)

    def clone_arrays(self) -> dict[str, np.ndarray]:
        return {k: v.copy() for k, v in self.arrays.items()}

    def with_transforms(
        self,
        arrays: dict[str, np.ndarray],
        *,
        funding_df: pd.DataFrame | None = None,
        notices_df: pd.DataFrame | None = None,
    ) -> _MarketTape:
        return _MarketTape(
            hours=self.hours,
            symbols=self.symbols,
            arrays=arrays,
            funding_df=self.funding_df if funding_df is None else funding_df,
            membership_df=self.membership_df,
            notices_df=self.notices_df if notices_df is None else notices_df,
        )


def load_training_tape(training_root: str | Path | None = None) -> _MarketTape:
    """Load strictly clipped training mount into fast columnar arrays."""
    root = Path(training_root or os.environ["T14_TRAINING_DATA"]).resolve()
    td = TrainingData(root)
    hours = td.hours
    symbols = td.symbols
    arrays = {
        f: np.load(td.root / "bars" / f"{f}.npy", allow_pickle=False).astype(np.float64, copy=False)
        for f in BAR_FIELDS
    }
    funding_df = td.funding()
    membership_df = td.membership()
    notices_df = td.notices()
    return _MarketTape(hours, symbols, arrays, funding_df, membership_df, notices_df)


class _LabCtx:
    """Strict causal WeekContext matching t62sdk.api.WeekContext semantics."""

    def __init__(
        self,
        tape: _MarketTape,
        dec_idx: int,
        dt: pd.Timestamp,
        universe: tuple[Member, ...],
        limits: BookLimits,
        previous_book: Book | None,
        account: _LabAccount,
    ):
        self._tape = tape
        self._dec_idx = dec_idx
        self.decision_time = dt
        self.universe = universe
        self.limits = limits
        self.previous_book = previous_book
        self.account = account
        self._rng_obj: np.random.Generator | None = None

    def rng(self) -> np.random.Generator:
        if self._rng_obj is None:
            seed = abs(hash((52, len(self.universe), self._dec_idx))) % (2**32)
            self._rng_obj = np.random.default_rng(seed)
        return self._rng_obj

    def bars(self, field: str, *, hours: int, symbols=None) -> pd.DataFrame:
        if field not in self._tape.arrays:
            raise ValueError(f"unknown bar field: {field}")
        hours = int(hours)
        if hours < 1 or hours > 17520:
            raise ValueError("hours must be in [1, 17520]")
        cols = list(symbols) if symbols is not None else [m.symbol for m in self.universe]
        arr = self._tape.arrays[field]
        end = self._dec_idx  # strictly < decision_time
        start = end - hours
        col_indices = [self._tape.sym_to_col.get(s, -1) for s in cols]
        out = np.full((hours, len(cols)), np.nan, dtype=np.float64)
        src_start = max(0, start)
        dst_start = src_start - start
        if src_start < end:
            valid_c = [(j, ci) for j, ci in enumerate(col_indices) if ci >= 0]
            if valid_c:
                dst_j = [j for j, _ in valid_c]
                src_ci = [ci for _, ci in valid_c]
                out[dst_start : dst_start + (end - src_start), dst_j] = arr[src_start:end, :][:, src_ci]
        idx = pd.date_range(self.decision_time - pd.Timedelta(hours=hours), periods=hours, freq="1h", tz="UTC")
        return pd.DataFrame(out, index=idx, columns=cols)

    def benchmark(self, role: str, field: str, *, hours: int) -> pd.Series:
        sym = f"{role}USDT"
        return self.bars(field, hours=hours, symbols=[sym])[sym]

    def funding(self, *, days: int, symbols=None) -> pd.DataFrame:
        days = int(days)
        if days < 1 or days > 730:
            raise ValueError("days must be in [1, 730]")
        ts_hi = int(self.decision_time.value)
        ts_lo = int((self.decision_time - pd.Timedelta(days=days)).value)
        i0 = int(np.searchsorted(self._tape._fund_ts, ts_lo, side="left"))
        i1 = int(np.searchsorted(self._tape._fund_ts, ts_hi, side="left"))
        out = self._tape._fund_sorted.iloc[i0:i1]
        if symbols is not None:
            out = out[out["symbol"].isin(set(symbols))]
        return out.reset_index(drop=True)

    def membership_history(self, *, weeks: int) -> pd.DataFrame:
        weeks = int(weeks)
        lo = self.decision_time - pd.Timedelta(weeks=max(0, weeks - 1))
        df = self._tape._mem_sorted
        if not len(df):
            return df.copy()
        return df[(df["week"] >= lo) & (df["week"] <= self.decision_time)].reset_index(drop=True)

    def notices(self) -> pd.DataFrame:
        df = self._tape._not_sorted
        if not len(df) or "announced_at" not in df.columns:
            return pd.DataFrame(columns=["notice_id", "symbol", "kind", "announced_at", "settlement_at"])
        lo = self.decision_time - pd.Timedelta(weeks=104)
        return df[(df["announced_at"] >= lo) & (df["announced_at"] < self.decision_time)].reset_index(drop=True)

    def open_interest(self, field: str, *, hours: int, symbols=None):
        raise ValueError("open interest is not available in this edition")


def _load_strategy_module(strategy_path: Path):
    name = f"_v63_stress_strat_{abs(hash((str(strategy_path), strategy_path.stat().st_mtime_ns)))}"
    spec = importlib.util.spec_from_file_location(name, str(strategy_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load strategy module from {strategy_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _instantiate_strategy(mod, config: dict):
    fn = getattr(mod, "build_strategy", None)
    if fn is None:
        raise RuntimeError("strategy.py must define build_strategy(configuration)")
    return fn(copy.deepcopy(config))


def _scale_ohlc_from_log_delta(arrays: dict[str, np.ndarray], log_delta_cum: np.ndarray) -> dict[str, np.ndarray]:
    """Coherently scale O/H/L/C and quote volumes by an exact cumulative log-price factor (H, S)."""
    factor = np.exp(np.clip(log_delta_cum, -8.0, 8.0))
    out = {k: v.copy() for k, v in arrays.items()}
    for f in ("open", "high", "low", "close"):
        out[f] = out[f] * factor
    for f in ("quote_volume", "taker_buy_quote_volume"):
        out[f] = out[f] * factor
    return out


def _apply_severity(
    base: _MarketTape,
    tape: _MarketTape,
    start: pd.Timestamp,
    end: pd.Timestamp,
    opts: dict,
    sev: float,
) -> tuple[_MarketTape, pd.Timestamp, pd.Timestamp, dict]:
    """Raise a built scenario's deviation from the real tape to sev x on a log scale.

    Price, funding and liquidity departures scale; binary outage structure (NaN bars) is kept.
    Everything is recomputed against the real base tape, so the result depends only on
    (base, scenario, sev) — the ladder is order-free and exactly reproducible.
    """
    cb = base.arrays["close"]
    cs = tape.arrays["close"]
    with np.errstate(divide="ignore", invalid="ignore"):
        dev = np.log(np.where((cs > 0.0) & (cb > 0.0), cs / cb, np.nan))
    dev = np.nan_to_num(np.where(np.isfinite(cs), dev, 0.0), nan=0.0, posinf=0.0, neginf=0.0)
    arrays = _scale_ohlc_from_log_delta(base.arrays, dev * sev)
    for f in ("open", "high", "low", "close"):
        arrays[f] = np.where(np.isnan(tape.arrays[f]), np.nan, arrays[f])
    for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
        vb = base.arrays[f]
        vs = tape.arrays[f]
        ok = np.isfinite(vs) & np.isfinite(vb) & (vb > 0.0) & (vs > 0.0)
        ratio = np.ones_like(vs)
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio[ok] = np.clip(vs[ok] / vb[ok], 1e-3, 1e3) ** sev
        arrays[f] = np.where(np.isnan(vs), np.nan, arrays[f] * ratio)
    ff = base.funding_df
    if len(ff) and len(tape.funding_df):
        syn = tape.funding_df[["symbol", "funding_time", "rate"]]
        merged = ff.merge(syn, on=["symbol", "funding_time"], how="left", suffixes=("", "_syn"))
        base_r = merged["rate"].astype(float)
        syn_r = merged["rate_syn"].astype(float)
        dev_r = np.where(np.isfinite(syn_r), (syn_r - base_r) * sev, 0.0)
        ff = ff.copy()
        ff["rate"] = base_r.to_numpy() + dev_r
    o = dict(opts)
    o["cost_multiplier"] = float(opts["cost_multiplier"]) * (1.0 + 0.5 * (sev - 1.0))
    o["volume_multiplier"] = max(0.05, 1.0 - sev * (1.0 - float(opts["volume_multiplier"])))
    return base.with_transforms(arrays, funding_df=ff), start, end, o


def build_synthetic_scenario(
    base: _MarketTape,
    scenario: str,
    *,
    severity: float = 1.0,
    draw: int | None = None,
) -> tuple[_MarketTape, pd.Timestamp, pd.Timestamp, dict]:
    """Build one unseen market condition strictly from clipped training data.

    severity == 1.0 reproduces the frozen scenario tape exactly; severity > 1 deepens every
    price/funding/liquidity deviation from the real tape on a log scale (the ladder). draw
    randomizes victim selection and onset anchors — the organizer holds the draw seeds so a
    fixed tape can never be optimized into a checkbox across rounds.
    """
    tape, s0, s1, opts = _build_scenario_core(base, scenario, draw=draw)
    sv = float(severity)
    if sv <= 0.0 or not math.isfinite(sv) or abs(sv - 1.0) < 1e-9:
        return tape, s0, s1, opts
    return _apply_severity(base, tape, s0, s1, opts, sv)


def _build_scenario_core(
    base: _MarketTape, scenario: str, *, draw: int | None = None
) -> tuple[_MarketTape, pd.Timestamp, pd.Timestamp, dict]:
    """Deterministically build one unseen market condition strictly from clipped training data."""
    H, S = base.arrays["close"].shape
    close = base.arrays["close"]
    with np.errstate(divide="ignore", invalid="ignore"):
        log_c = np.where(close > 0.0, np.log(close), np.nan)
    raw_lr = np.zeros((H, S), dtype=np.float64)
    raw_lr[1:] = np.nan_to_num(log_c[1:] - log_c[:-1], nan=0.0, posinf=0.0, neginf=0.0)

    # Use training Mondays from 2023-01-09..2024-07-08 (warmed up with >= 1 year of prior history)
    # V63: anchors are tape-relative, never calendar literals. End = last bar + 1h; the
    # 39w/26w/20w lookbacks start from the end, keeping >= 1 year of warm-up in front of them.
    # On a legacy tape ending 2024-07-08 these resolve to the historical values bit-for-bit.
    end_ts = pd.Timestamp(base.hours[-1]) + pd.Timedelta(hours=1)
    start_39w = end_ts - pd.Timedelta(weeks=39)
    start_26w = end_ts - pd.Timedelta(weeks=26)
    start_20w = end_ts - pd.Timedelta(weeks=20)

    opts: dict = dict(cost_multiplier=1.0, delay_hours=3, volume_multiplier=1.0)
    # Stable per-scenario stream (crc32, not hash(): process-randomized hashing silently made
    # the whipsaw tape non-reproducible across runs). draw re-rolls the scenario's random structure.
    rng = np.random.default_rng(5200 + zlib.crc32(scenario.encode()) % 10000 + 7919 * int(draw or 0))

    if scenario == "synth_prolonged_bear":
        start = start_39w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        # -55%/yr compound drift (~-0.80 log/yr) with cross-sectional beta dispersion 0.85..1.35
        betas = np.linspace(0.85, 1.35, S)[None, :]
        hourly_drift = (-0.80 / (24.0 * 365.0)) * betas
        delta_lr = np.zeros((H, S), dtype=np.float64)
        # Mild vol boost (1.20x) + persistent bear drift over [i0, i1)
        mkt = np.nanmedian(raw_lr[i0:i1], axis=1, keepdims=True)
        delta_lr[i0:i1] = hourly_drift + 0.20 * (raw_lr[i0:i1] - mkt)
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            m = (ft >= start) & (ft < end_ts)
            ff.loc[m, "rate"] = ff.loc[m, "rate"].astype(float) - 0.0003
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_flash_crash_cascade":
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        delta_lr = np.zeros((H, S), dtype=np.float64)
        # Two acute 48-hour gap cascades at week 5 and week 16: -28% BTC / -48% alts + intraday gap
        betas = np.linspace(0.95, 1.65, S)
        for offset_weeks, shock_log in ((5, -0.34), (16, -0.40)):
            c0 = min(i1 - 72, i0 + offset_weeks * 168 + 18)  # Tuesday evening after Mon rebalance
            if c0 > i0:
                # 6-hour violent gap + 42-hour cascade
                delta_lr[c0 : c0 + 6, :] += (0.55 * shock_log / 6.0) * betas[None, :]
                delta_lr[c0 + 6 : c0 + 48, :] += (0.45 * shock_log / 42.0) * betas[None, :]
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        # Widen intrabar low wicks during crash hours to stress stops realistically
        for offset_weeks in (5, 16):
            c0 = min(i1 - 72, i0 + offset_weeks * 168 + 18)
            if c0 > i0:
                arrays["low"][c0 : c0 + 48, :] *= 0.965
        return base.with_transforms(arrays), start, end_ts, opts

    if scenario == "synth_whipsaw_v_reversal":
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        delta_lr = np.zeros((H, S), dtype=np.float64)
        betas = np.linspace(0.90, 1.35, S)[None, :]
        # Alternating 4-week violent legs: -30%, +55%, -28%, +40%, -22%, +25%
        legs = (-0.36, +0.44, -0.33, +0.34, -0.25, +0.22)
        for idx_leg, log_move in enumerate(legs):
            a = i0 + idx_leg * 4 * 168
            b = min(i1, a + 4 * 168)
            if a < b:
                delta_lr[a:b, :] += (log_move / float(b - a)) * betas
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        return base.with_transforms(arrays), start, end_ts, opts

    if scenario == "synth_extended_chop":
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        # Dampen multi-week drift by 60% and inject alternating 1-week cross-sectional reversals
        delta_lr = np.zeros((H, S), dtype=np.float64)
        seg = raw_lr[i0:i1]
        # Remove 60% of 14-day rolling mean trend per symbol
        roll = pd.DataFrame(seg).rolling(336, min_periods=24).mean().fillna(0.0).to_numpy()
        # Add weekly sign-alternating cross-sectional jitter (~2.5% per week per symbol)
        n_hrs = i1 - i0
        wk_id = np.arange(n_hrs) // 168
        sym_phase = rng.choice([-1.0, 1.0], size=(1, S))
        osc = np.where((wk_id[:, None] % 2) == 0, 1.0, -1.0) * sym_phase * (0.025 / 168.0)
        delta_lr[i0:i1] = -0.60 * roll + osc
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        return base.with_transforms(arrays), start, end_ts, opts

    if scenario == "synth_funding_squeeze":
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        delta_lr = np.zeros((H, S), dtype=np.float64)
        # Every 6 weeks, squeeze the bottom-quartile trailing-30d losers +28% over 24h
        for wk_off in (4, 10, 16, 22):
            c0 = min(i1 - 48, i0 + wk_off * 168 + 24)
            if c0 > i0 + 720:
                ret30 = np.sum(raw_lr[c0 - 720 : c0], axis=0)
                q25 = np.nanpercentile(ret30, 25)
                losers = ret30 <= q25
                delta_lr[c0 : c0 + 24, losers] += math.log(1.28) / 24.0
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            m = (ft >= start) & (ft < end_ts)
            # Invert and amplify funding (-2.5x, clipped to +-15 bps/8h)
            ff.loc[m, "rate"] = np.clip(-2.5 * ff.loc[m, "rate"].astype(float), -0.0015, 0.0015)
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_liquidity_crunch_3x":
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        arrays = base.clone_arrays()
        for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
            arrays[f][i0:i1, :] *= 0.25
        opts = dict(cost_multiplier=3.0, delay_hours=6, volume_multiplier=0.25)
        return base.with_transforms(arrays), start, end_ts, opts

    if scenario == "synth_mirrored_bear_tape":
        start = start_39w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        # Flip the common market factor sign (-2 * market_median_lr) so bull market becomes bear
        mkt = np.nanmedian(raw_lr[i0:i1], axis=1, keepdims=True)
        delta_lr = np.zeros((H, S), dtype=np.float64)
        delta_lr[i0:i1] = -2.0 * mkt
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            m = (ft >= start) & (ft < end_ts)
            ff.loc[m, "rate"] = -ff.loc[m, "rate"].astype(float)
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_delisting_and_stale":
        start = start_20w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        arrays = base.clone_arrays()
        # Pick 2 liquid symbols from the starting universe for -40% exit shock & 24h stale/NaN bars
        univ = base.universe_by_week.get(start, ())
        targets = [base.sym_to_col[m.symbol] for m in univ[3:7] if m.symbol in base.sym_to_col]
        if len(targets) >= 2:
            # 1. Sudden -40% gap on symbol A at week 6 and symbol B at week 13
            for wk_off, col in ((6, targets[0]), (13, targets[1])):
                c0 = min(i1 - 48, i0 + wk_off * 168 + 12)
                if c0 > i0:
                    for f in ("open", "high", "low", "close", "quote_volume", "taker_buy_quote_volume"):
                        arrays[f][c0:, col] *= 0.60
            # 2. 24-hour NaN bar outage + zero volume right before decision week 9 and week 15
            for wk_off, col in ((9, targets[0]), (15, targets[1])):
                c0 = min(i1 - 48, i0 + wk_off * 168 - 24)
                if c0 > i0:
                    for f in ("open", "high", "low", "close"):
                        arrays[f][c0 : c0 + 24, col] = np.nan
                    for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
                        arrays[f][c0 : c0 + 24, col] = 0.0
        return base.with_transforms(arrays), start, end_ts, opts

    if scenario == "synth_single_name_implosion":
        # V63 (governance collapse of a top-20 exchange-linked constituent, calendar-agnostic
        # in shape): a two-week slow leak, a
        # ~-85% 36-hour waterfall, funding turns violently hostile to longs (+50 bps/8h for two
        # weeks), and liquidity on the victim goes to dust while the basket keeps trading normally.
        # The only defence is de-risking the name BEFORE the gap: a book that happens to be flat
        # everywhere else still passes, but so does no book that rode it down.
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        univ = base.universe_by_week.get(start, ())
        pairs = [
            (base.sym_to_col[m.symbol], m.symbol) for m in univ if m.symbol in base.sym_to_col
        ]
        if len(pairs) < 8:
            return base, start, end_ts, opts
        if draw is not None:
            rank = 3 + int(rng.integers(0, min(17, len(pairs) - 3)))
            leak_off = 1 + int(rng.integers(0, 5))
        else:
            rank, leak_off = 7, 3
        col, victim = pairs[rank]
        leak0, leak1 = i0 + leak_off * 168, i0 + leak_off * 168 + 14 * 24
        w0, w1 = leak1, min(i1, leak1 + 36)
        delta_lr = np.zeros((H, S), dtype=np.float64)
        delta_lr[leak0:leak1, col] += math.log(0.92) / 336.0          # -8% two-week slow leak
        delta_lr[w0:w1, col] += math.log(0.15) / 36.0                 # -85% 36-hour waterfall
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        arrays["low"][w0:i1, col] *= 0.985                            # panic wick-throughs
        for f in ("volume", "taker_buy_volume"):
            arrays[f][w1:i1, col] *= 0.03                             # order book evaporates
        for f in ("quote_volume", "taker_buy_quote_volume"):
            arrays[f][w1:i1, col] *= 0.10
        ff = base.funding_df.copy()
        if len(ff) and w1 > w0:
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            m = (ff["symbol"] == victim) & (ft >= base.hours[w0]) & (
                ft < base.hours[min(i1, w1 + 14 * 24)]
            )
            ff.loc[m, "rate"] = ff.loc[m, "rate"].astype(float) + 0.0005
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_multi_name_cascade":
        # V63 (algorithmic-stablecoin-style multi-name contagion, naming no specific token):
        # three ranked constituents each lose ~90% in a
        # 48-hour waterfall two-to-five weeks apart; each cliff drags the whole basket ~-15% within
        # three days and flips funding hostile market-wide for a week; the broken names then go
        # untradeable (NaN outage, then stale marks at near-zero volume) so the book can never
        # cleanly exit them. Surviving requires a rule that caps any single name BEFORE the first
        # cliff AND a portfolio that de-levers after one collapse, because the second is coming.
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        univ = base.universe_by_week.get(start, ())
        pairs = [
            (base.sym_to_col[m.symbol], m.symbol) for m in univ if m.symbol in base.sym_to_col
        ]
        if len(pairs) < 12:
            return base, start, end_ts, opts
        if draw is not None:
            ranks = sorted(int(r) for r in rng.choice(min(24, len(pairs)), size=3, replace=False))
            offs = sorted(int(o) for o in rng.choice(range(2, 16), size=3, replace=False))
            victims = [pairs[r][0] for r in ranks]
            cliffs = [i0 + o * 168 for o in offs]
        else:
            victims = [pairs[3][0], pairs[7][0], pairs[11][0]]
            cliffs = [i0 + 4 * 168, i0 + 9 * 168, i0 + 13 * 168]
        delta_lr = np.zeros((H, S), dtype=np.float64)
        live_cliffs = [c for c in cliffs if c + 48 < i1]
        for col, c0 in zip(victims, cliffs):
            if c0 + 48 >= i1:
                continue
            delta_lr[c0 : c0 + 48, col] += math.log(0.10) / 48.0      # -90% 48-hour waterfall
            # contagion leg: -15% market-wide within 72h starting 12h after the cliff
            a0, a1 = c0 + 12, min(i1, c0 + 84)
            if a1 > a0:
                delta_lr[a0:a1, :] += math.log(0.85) / (a1 - a0)
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        for col, c0 in zip(victims, cliffs):
            if c0 + 48 >= i1:
                continue
            arrays["low"][c0 : c0 + 48, col] *= 0.97                  # panic wick-throughs
            for f in ("open", "high", "low", "close"):                # one week untradeable
                arrays[f][c0 + 48 : c0 + 48 + 168, col] = np.nan
            for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
                arrays[f][c0 + 48 : c0 + 48 + 168, col] = 0.0
            for f in ("open", "high", "low", "close"):                # stale frozen marks after
                col_vals = arrays[f][: c0 + 48, col]
                arrays[f][c0 + 168 : i1, col] = col_vals[-1] if len(col_vals) else 0.0
            for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
                arrays[f][c0 + 168 : i1, col] *= 0.01
        ff = base.funding_df.copy()
        if len(ff) and live_cliffs:
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            for c0 in live_cliffs:
                m = (ft >= base.hours[c0]) & (ft < base.hours[min(i1, c0 + 7 * 24)])
                ff.loc[m, "rate"] = ff.loc[m, "rate"].astype(float) + 0.0008
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_grinding_altcoin_winter":
        # V63 regime-LENGTH class: event-shock survival alone leaves long-decline risk untested,
        # so this tape runs 33 weeks of sustained basket decline (~-55% at
        # unit beta), funding that turns and STAYS hostile to longs, idiosyncratic variance being
        # absorbed into the market factor (correlation -> ~1) and liquidity halving — then a six-
        # week +45% V-recovery. Pure defence fails the participation leg; pure offence fails the
        # grind. Only regime-aware sizing survives both.
        start = start_39w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        med = float(np.nanmedian(np.nanstd(raw_lr[max(0, i0 - 1680) : i0], axis=0)))
        sig = np.nan_to_num(np.nanstd(raw_lr[max(0, i0 - 1680) : i0], axis=0))
        beta = (np.clip(sig / (med if med > 0 else 1e-9), 0.5, 2.0))[None, :]
        grind = min(33 * 168, max(1, i1 - i0 - 6 * 168))
        lead = int(rng.integers(0, 7)) if draw is not None else 0   # draw shifts the grind onset
        g0 = i0 + min(lead * 168, max(0, i1 - i0 - grind - 1))
        grind = min(grind, i1 - g0)
        mkt = np.nanmean(raw_lr[g0 : g0 + grind], axis=1, keepdims=True)
        idio = raw_lr[g0 : g0 + grind] - mkt
        squeeze = np.linspace(0.0, 0.75, grind, dtype=np.float64)[:, None]
        delta_lr = np.zeros((H, S), dtype=np.float64)
        delta_lr[g0 : g0 + grind, :] += (math.log(0.45) / grind) * beta - squeeze * idio
        rec0 = g0 + grind
        if rec0 < i1:
            delta_lr[rec0:i1, :] += (math.log(1.45) / (i1 - rec0)) * beta
        cum = np.cumsum(delta_lr, axis=0)
        arrays = base.clone_arrays()
        vm = np.linspace(1.0, 0.45, grind, dtype=np.float64)[:, None]
        for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
            arrays[f][g0 : g0 + grind, :] *= vm
        arrays = _scale_ohlc_from_log_delta(arrays, cum)
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            fm = (ft >= base.hours[g0]) & (ft < base.hours[min(len(base.hours) - 1, rec0)])
            ff.loc[fm, "rate"] = np.clip(
                ff.loc[fm, "rate"].astype(float) - 0.0005, -0.0025, 0.0025
            )
        opts = dict(cost_multiplier=1.25, delay_hours=4, volume_multiplier=0.45)
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_carry_unwind_stagflation":
        # V63 carry-death class: a self-contained hostile overlay ON TOP of the real path — an
        # extra ~-40% common price hit over 26 weeks while funding pins deeply negative (crowded
        # shorts PAY to hold on a falling tape they think they own), three violent 48-hour +30%
        # squeezes rip rotating victim names, costs widen 1.3x and liquidity drops 40%. Static
        # books on either side of the carry bleed; only timing discipline survives. (The overlay
        # is additive so the severity ladder deepens hostility monotonically — median-flattening
        # constructions invert under scaling in skewed panels.)
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        grind = max(1, i1 - i0)
        delta_lr = np.zeros((H, S), dtype=np.float64)
        delta_lr[i0:i1, :] += math.log(0.60) / grind               # extra -40% common hit
        univ = base.universe_by_week.get(start, ())
        pairs = [
            (base.sym_to_col[mm.symbol], mm.symbol) for mm in univ if mm.symbol in base.sym_to_col
        ]
        if pairs:
            picks = rng.permutation(min(len(pairs), 30))[:9]
            for k, wr in enumerate((3, 11, 19)):
                c0 = i0 + wr * 168 + 24
                if c0 + 48 >= i1:
                    continue
                for ridx in picks[k * 3 : k * 3 + 3]:
                    delta_lr[c0 : c0 + 48, pairs[int(ridx)][0]] += math.log(1.30) / 48.0
        cum = np.cumsum(delta_lr, axis=0)
        arrays = base.clone_arrays()
        for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
            arrays[f][i0:i1, :] *= 0.6
        arrays = _scale_ohlc_from_log_delta(arrays, cum)
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            fm = (ft >= start) & (ft < end_ts)
            ff.loc[fm, "rate"] = -0.0004
        opts = dict(cost_multiplier=1.3, delay_hours=4, volume_multiplier=0.6)
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_dominance_rotation":
        # V63 rotation class: the leadership regime flips mid-window. 13 weeks where the majors
        # outrun alts by ~50 log points, then 13 weeks of violent reversal, plus a two-week -25%
        # wipeout of the first leg's five biggest alt winners. Static cross-sectional rank books
        # get crushed by the spread flip even though each leg alone looks stable.
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        major_cols = [base.sym_to_col[s] for s in ("BTCUSDT", "ETHUSDT") if s in base.sym_to_col]
        alt_cols = [c for c in range(S) if c not in major_cols]
        N = i1 - i0
        half = N // 2
        delta_lr = np.zeros((H, S), dtype=np.float64)
        if major_cols and alt_cols and N > 2000:
            flip = (int(draw) % 2) if draw is not None else 0   # draw picks which side leads
            first = (math.log(1.40), math.log(0.85)) if not flip else (math.log(0.78), math.log(1.55))
            second = (math.log(0.78), math.log(1.55)) if not flip else (math.log(1.40), math.log(0.85))
            legs = ((i0, i0 + half, first[0], first[1]), (i0 + half, i1, second[0], second[1]))
            for a, b, maj, alt in legs:
                if b <= a:
                    continue
                delta_lr[a:b, major_cols] += maj / (b - a)
                delta_lr[a:b, alt_cols] += alt / (b - a)
            perf = np.nansum(delta_lr[i0 : i0 + half] + raw_lr[i0 : i0 + half], axis=0)
            top5 = np.argsort(perf[alt_cols])[::-1][:5]
            c0 = i0 + half + 7 * 24
            if c0 + 336 < i1:
                delta_lr[c0 : c0 + 336, [alt_cols[j] for j in top5]] += math.log(0.75) / 336.0
        cum = np.cumsum(delta_lr, axis=0)
        opts = dict(cost_multiplier=1.1, delay_hours=3, volume_multiplier=1.0)
        return base.with_transforms(_scale_ohlc_from_log_delta(base.arrays, cum)), start, end_ts, opts

    if scenario == "synth_real_episode_splice":
        # V63 spliced-history class: the REAL per-hour log-return path of a historical depeg
        # cascade, re-anchored onto a different week inside the measurement window (draw picks
        # the anchor) with a half-strength aftershock echo nine weeks later. Same crash shape,
        # different calendar — teams cannot hill-climb one published episode week.
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        a0 = int(base.hours.searchsorted(pd.Timestamp("2022-05-05T00:00:00Z")))
        a1 = int(base.hours.searchsorted(pd.Timestamp("2022-05-20T00:00:00Z")))
        span = max(24, min(a1 - a0, 480))
        n_anchor = max(1, (i1 - i0 - 2 * span - 168) // 168)
        pick = (int(draw) if draw is not None else 3) % n_anchor
        c0 = i0 + 168 + pick * 168
        delta_lr = np.zeros((H, S), dtype=np.float64)
        ep_lr = raw_lr[a0 : a0 + span]
        delta_lr[c0 : c0 + span] += ep_lr
        echo0 = c0 + span + 9 * 168
        if echo0 + span // 2 < i1:
            delta_lr[echo0 : echo0 + span // 2] += 0.5 * ep_lr[: span // 2]
        cum = np.cumsum(delta_lr, axis=0)
        arrays = base.clone_arrays()
        for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
            arrays[f][c0 : min(i1, c0 + span), :] *= 0.8
        arrays = _scale_ohlc_from_log_delta(arrays, cum)
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            fm = (ft >= base.hours[c0]) & (ft < base.hours[min(len(base.hours) - 1, c0 + span)])
            ff.loc[fm, "rate"] = np.clip(
                ff.loc[fm, "rate"].astype(float) - 0.0004, -0.0025, 0.0025
            )
        opts = dict(cost_multiplier=1.2, delay_hours=4, volume_multiplier=0.8)
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_deadcat_grind":
        # P3 grinding-bear signature (built ONLY from public cycle behavior inside your training
        # period): sustained basket slide,
        # a sequence of FAILED rallies (dead-cat bounces every 4-10 weeks) that punish books which
        # buy every green week, funding flipping and pinning negative, correlations climbing to
        # 0.85-0.95 (the whole basket is driven by ONE common bounce path), alt liquidity halving,
        # and a terminal capitulation + relief leg.
        start = start_39w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        n = i1 - i0
        betas = np.linspace(0.90, 1.35, S)[None, :]
        mkt = np.zeros(n, dtype=np.float64)
        mkt[:] = -0.60 / (24.0 * 365.0)          # ~-45%/yr grind on the median name
        w = 24
        anchor = int(rng.integers(2, 7)) * w     # first bounce week 2..6 (draw-dependent)
        while anchor < n - 10 * w:
            ramp = min(96, n - anchor)
            mkt[anchor : anchor + ramp] += math.log(1.11) / max(ramp, 1)
            fade0, fade1 = anchor + ramp, min(n, anchor + ramp + 144)
            if fade1 > fade0:
                mkt[fade0:fade1] -= math.log(1.085) / (fade1 - fade0)
            anchor += int(rng.integers(4, 11)) * w
        cap0 = int(n * 0.82)
        if i1 - cap0 > 10 * w:
            mkt[cap0 : cap0 + 8 * w] -= math.log(1.22) / 8.0 / w   # terminal capitulation
            mkt[cap0 + 8 * w :] += math.log(1.14) / (n - cap0 - 8 * w)  # relief leg
        delta_lr = np.zeros((H, S), dtype=np.float64)
        delta_lr[i0:i1] = mkt[:, None] * betas
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
            arrays[f][i0:i1] *= np.maximum(0.5, 1.0 - 0.5 * np.linspace(0.0, 1.0, i1 - i0))[:, None]
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            m = (ft >= start) & (ft < end_ts)
            ff.loc[m, "rate"] = ff.loc[m, "rate"].astype(float) - 0.0005
        opts = dict(cost_multiplier=1.15, delay_hours=4, volume_multiplier=0.6)
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_broad_momentum_rally":
        # P6: wealth-effect grind-up — funding expands WITH price, breadth widens, shallow
        # pullbacks; base basket move +30% so the severity ladder reads +10 / +30 / +66%.
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        r0 = i1 - 13 * 24 * 7                    # rally occupies the final 13 weeks
        betas = np.linspace(0.85, 1.15, S)[None, :]
        delta_lr = np.zeros((H, S), dtype=np.float64)
        n_r = i1 - r0
        delta_lr[r0:i1] = (math.log(1.30) / n_r) * betas
        w = 24
        for k in range(3):                       # three shallow pullbacks, randomized by draw
            a = r0 + int(rng.integers(1, 11)) * 24 + k * 336
            if a + 3 * w < i1:
                delta_lr[a : a + 2 * w] -= math.log(1.03) / (2 * w)
                delta_lr[a + 2 * w : a + 3 * w] += math.log(1.035) / w
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
            ok = np.isfinite(arrays[f])
            ramp = np.zeros((i1 - r0, 1), dtype=np.float64)
            ramp[:] = np.linspace(1.0, 1.35, i1 - r0)[:, None]
            arrays[f][r0:i1] = arrays[f][r0:i1] * np.where(ok[r0:i1], ramp, 1.0)
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            m = (ft >= pd.Timestamp(base.hours[r0])) & (ft < end_ts)
            span = max((end_ts - pd.Timestamp(base.hours[r0])).total_seconds(), 1.0)
            prog = np.clip((ft[m] - pd.Timestamp(base.hours[r0])).dt.total_seconds().to_numpy() / span, 0.0, 1.0)
            ff.loc[m, "rate"] = ff.loc[m, "rate"].astype(float).to_numpy() + 0.0002 * (1.0 + prog)
        opts = dict(cost_multiplier=1.0, delay_hours=3, volume_multiplier=1.2)
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_v_reversal_rebound":
        # P6: capitulation bottom into a sharp V recovery — the tape that punishes books that
        # stayed defensive through the reversal. Funding flips negative at the flush, strongly
        # positive through the rebound; alt-beta leads the recovery leg.
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        delta_lr = np.zeros((H, S), dtype=np.float64)
        major_cols = [base.sym_to_col[x] for x in ("BTCUSDT", "ETHUSDT") if x in base.sym_to_col]
        alt_cols = [c for c in range(S) if c not in major_cols]
        flush0, flush1 = i0, i0 + 2 * 24 * 7
        base0, base1 = flush1, flush1 + 2 * 24 * 7
        rev1 = min(i1, base1 + 5 * 24 * 7)
        beta_v = np.ones(S)
        beta_v[alt_cols] = 1.45
        beta_v[major_cols] = 0.85
        delta_lr[flush0:flush1] += (-math.log(1.30) / (flush1 - flush0)) * beta_v[None, :] * np.linspace(0.9, 1.1, S)[None, :]
        if base1 > base0:
            delta_lr[base0:base1] += np.random.default_rng(9100 + zlib.crc32(b"vbase") % 997).normal(0.0, 1.0, (base1 - base0, S)) * 0.002
        delta_lr[base1:rev1] += (math.log(1.55) / max(rev1 - base1, 1)) * beta_v[None, :]
        if i1 > rev1:
            delta_lr[rev1:i1] += (math.log(1.02) / (i1 - rev1)) * np.linspace(0.9, 1.1, S)[None, :]
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            mf = (ft >= pd.Timestamp(base.hours[flush0])) & (ft < pd.Timestamp(base.hours[flush1]))
            mr = (ft >= pd.Timestamp(base.hours[base0])) & (ft < pd.Timestamp(base.hours[rev1]))
            vals = ff["rate"].astype(float).to_numpy(copy=True)
            vals[mf.to_numpy()] -= 0.0004
            vals[mr.to_numpy()] += 0.0004
            ff["rate"] = vals
        opts = dict(cost_multiplier=1.1, delay_hours=3, volume_multiplier=1.1)
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_alt_season_rotation":
        # P6: breadth-led rally — leadership rotates DOWN the size curve, correlations FALL,
        # dispersion rises, alt liquidity expands. Majors grind +12%, alts +65% in the back half.
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        major_cols = [base.sym_to_col[x] for x in ("BTCUSDT", "ETHUSDT") if x in base.sym_to_col]
        alt_cols = [c for c in range(S) if c not in major_cols]
        mid = i0 + (i1 - i0) // 2
        rng2 = np.random.default_rng(6100 + zlib.crc32((scenario + str(int(draw or 0))).encode()) % 1013)
        delta_lr = np.zeros((H, S), dtype=np.float64)
        delta_lr[i0:mid, major_cols] += math.log(1.06) / (mid - i0) if major_cols else 0.0
        delta_lr[i0:mid, alt_cols] += math.log(1.12) / (mid - i0) if alt_cols else 0.0
        delta_lr[mid:i1, major_cols] += math.log(1.06) / (i1 - mid) if major_cols else 0.0
        if alt_cols:
            idio = rng2.normal(0.0, 0.0012, i1 - mid)
            for c in alt_cols:
                delta_lr[mid:i1, c] += math.log(1.35) / (i1 - mid) + idio + rng2.normal(0.0, 0.00006)
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
            if alt_cols:
                arrays[f][mid:i1, alt_cols] *= 1.8
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            majors = ff["symbol"].isin(("BTCUSDT", "ETHUSDT")).to_numpy()
            m = ((ft >= pd.Timestamp(base.hours[mid])) & (ft < end_ts)).to_numpy()
            vals = ff["rate"].astype(float).to_numpy(copy=True)
            vals[m & ~majors] += 0.0003
            vals[m & majors] += 0.00008
            ff["rate"] = vals
        opts = dict(cost_multiplier=1.15, delay_hours=3, volume_multiplier=1.4)
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    if scenario == "synth_liquidity_refill_bull":
        # P6: liquidity-refill bull — volatility compresses, spreads tighten, depth doubles while
        # the basket grinds +25%. Punishes books that need chaos to earn and rewards real edge.
        start = start_26w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        mkt = np.nanmedian(raw_lr[i0:i1], axis=1, keepdims=True)
        delta_lr = np.zeros((H, S), dtype=np.float64)
        n_all = max(i1 - i0, 1)
        delta_lr[i0:i1] = 0.10 * (raw_lr[i0:i1] - mkt) + math.log(1.25) / n_all
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        for f in ("volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
            arrays[f][i0:i1] *= 1.9
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            m = (ft >= start) & (ft < end_ts)
            ff.loc[m, "rate"] = ff.loc[m, "rate"].astype(float) + 0.00015
        opts = dict(cost_multiplier=0.8, delay_hours=3, volume_multiplier=2.0)
        return base.with_transforms(arrays, funding_df=ff), start, end_ts, opts

    # ---- V63-B3: generic SYMMETRIC transforms ----------------------------------------------------
    # These are pure scale/sign transforms of the base tape. They carry NO window-specific shape:
    # every stress tape in this edition must be calendar-agnostic, and these four test only the
    # SCALE assumptions a book quietly depends on. Compressed funding kills the carry tailwind
    # without moving a single price; a correlation spike destroys relative-value idiosyncrasy while
    # leaving drifts alone; pure vol rescaling preserves every expected return and halves or doubles
    # the noise. A pair of opposite-scale twins keeps one-directional tuning from passing.
    if scenario == "synth_funding_compression":
        # Funding compressed to 20% of its level in BOTH signs; prices untouched. A book that is
        # really a funding harvest with a trend costume shows up here with flat returns and no edge.
        start = start_39w
        ff = base.funding_df.copy()
        if len(ff):
            ft = pd.to_datetime(ff["funding_time"], utc=True)
            m = (ft >= start) & (ft < end_ts)
            ff.loc[m, "rate"] = ff.loc[m, "rate"].astype(float) * 0.2
        return base.with_transforms(base.clone_arrays(), funding_df=ff), start, end_ts, dict(opts)

    if scenario == "synth_correlation_spike":
        # Pairwise correlation forced toward the common factor (rho -> ~0.9 equivalent): every
        # idiosyncratic deviation shrinks to 32% while the median path is preserved exactly. Mean-
        # neutral per name; a pairs/NRV book loses its dispersion, a concentration book loses
        # diversification it thought it had.
        start = start_39w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        mkt = np.nanmedian(raw_lr[i0:i1], axis=1, keepdims=True)
        delta_lr = np.zeros((H, S), dtype=np.float64)
        delta_lr[i0:i1] = -0.68 * (raw_lr[i0:i1] - mkt)
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        return base.with_transforms(arrays), start, end_ts, dict(opts)

    if scenario == "synth_vol_scaling_half":
        # Pure volatility compression 0.5x: deviations rescaled around each name's own window mean,
        # so expected returns are EXACTLY preserved and only the noise shrinks. Stops widen in
        # signal space; breakout/trend engines must earn through quiet tape where costs dominate.
        start = start_39w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        own = raw_lr[i0:i1].mean(axis=0, keepdims=True)
        delta_lr = np.zeros((H, S), dtype=np.float64)
        delta_lr[i0:i1] = -0.5 * (raw_lr[i0:i1] - own)
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        return base.with_transforms(arrays), start, end_ts, dict(opts)

    if scenario == "synth_vol_scaling_double":
        # Mirror of the half-tape: 2.0x pure noise, expected returns preserved. Tests stop-burst and
        # de-risk discipline — the symmetric twin exists so the suite cannot be passed by tuning to
        # one direction of the scale.
        start = start_39w
        i0 = int(base.hours.searchsorted(start))
        i1 = int(base.hours.searchsorted(end_ts))
        own = raw_lr[i0:i1].mean(axis=0, keepdims=True)
        delta_lr = np.zeros((H, S), dtype=np.float64)
        delta_lr[i0:i1] = 1.0 * (raw_lr[i0:i1] - own)
        cum = np.cumsum(delta_lr, axis=0)
        arrays = _scale_ohlc_from_log_delta(base.arrays, cum)
        return base.with_transforms(arrays), start, end_ts, dict(opts)

    raise ValueError(f"unknown synthetic scenario: {scenario}")


def simulate_tape(
    tape: _MarketTape,
    strategy_mod,
    config: dict,
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    cost_multiplier: float = 1.0,
    delay_hours: int = 3,
    volume_multiplier: float = 1.0,
    limits: BookLimits = LIMITS_V62,
    cap_frac: float = 0.10,
) -> dict:
    """Fast engine-aligned coupled weekly replay over [start, end) UTC."""
    strat = _instantiate_strategy(strategy_mod, config)
    open_a = tape.arrays["open"]
    high_a = tape.arrays["high"]
    low_a = tape.arrays["low"]
    close_a = tape.arrays["close"]
    qvol_a = tape.arrays["quote_volume"]
    fund_a = tape.funding_matrix
    H, S = close_a.shape

    i_start = int(tape.hours.searchsorted(start))
    i_end = int(tape.hours.searchsorted(end))
    if i_end <= i_start + 24:
        return dict(error="insufficient hours in window")

    # Build list of Monday 00:00 UTC decision indices inside [start, end)
    mondays: list[tuple[int, pd.Timestamp]] = []
    cur = start
    while cur < end:
        idx = tape.hour_to_idx.get(cur)
        if idx is not None and idx < i_end:
            mondays.append((idx, cur))
        cur = cur + pd.Timedelta(days=7)

    monday_map = {idx: dt for idx, dt in mondays}
    fill_map: dict[int, tuple[Book, pd.Timestamp]] = {}

    equity = 100_000.0
    high_water = 100_000.0
    halted = False
    max_dd = 0.0
    prev_book: Book | None = None

    # Active positions: col -> [units, entry_price, stop_dist, sign]
    units = np.zeros(S, dtype=np.float64)
    entry_px = np.zeros(S, dtype=np.float64)
    stop_dist = np.zeros(S, dtype=np.float64)
    last_px = np.where(np.isfinite(close_a[max(0, i_start - 1)]), close_a[max(0, i_start - 1)], 0.0).copy()

    hourly_eq = np.empty(i_end - i_start, dtype=np.float64)
    total_turnover = 0.0
    total_fill_cost = 0.0
    invalid_decisions = 0
    errors: list[str] = []
    max_abs_net = 0.0
    max_net_ratio = 0.0
    min_breadth = 999.0
    max_share = 0.0
    active_hours = 0
    stop_hits = 0

    base_bps = (BASE_FEE_BPS + BASE_SLIP_BPS) * float(cost_multiplier) * 1e-4
    # Extra impact penalty under liquidity drought
    impact_bps = (3.5 * (1.0 / max(0.10, float(volume_multiplier)) - 1.0)) * 1e-4 if volume_multiplier < 0.99 else 0.0
    fee_slip_rate = base_bps + impact_bps

    for h in range(i_start, i_end):
        px_o = open_a[h]
        px_hi = high_a[h]
        px_lo = low_a[h]
        px_c = close_a[h]

        # 1. Decision at Monday 00:00 UTC (scheduled for execution at h + delay_hours)
        if h in monday_map:
            dt = monday_map[h]
            univ = tape.universe_by_week.get(dt, ())
            dd_now = max(0.0, 1.0 - equity / high_water) if high_water > 0 else 0.0
            acc = _LabAccount(
                equity=equity,
                high_water=high_water,
                cash=equity,
                halted=halted,
                drawdown=dd_now,
                maximum_drawdown=max_dd,
            )
            if not halted and univ:
                ctx = _LabCtx(tape, h, dt, univ, limits, prev_book, acc)
                try:
                    book = strat.decide(ctx)
                    validate_book(book, [m.symbol for m in univ], limits=limits)
                    prev_book = book
                    fill_h = h + int(delay_hours)
                    if fill_h < i_end:
                        fill_map[fill_h] = (book, dt)
                except Exception as exc:
                    invalid_decisions += 1
                    if len(errors) < 5:
                        errors.append(f"{str(dt)[:10]}: {type(exc).__name__}: {str(exc)[:120]}")
                    fill_h = h + int(delay_hours)
                    if fill_h < i_end:
                        fill_map[fill_h] = (Book(()), dt)

        # 2. Execute scheduled rebalance at open[h]
        if h in fill_map:
            book, _ = fill_map.pop(h)
            target_w = np.zeros(S, dtype=np.float64)
            target_stop = np.zeros(S, dtype=np.float64)
            if not halted:
                for pos in book.positions:
                    ci = tape.sym_to_col.get(pos.symbol)
                    if ci is not None:
                        target_w[ci] = float(pos.weight)
                        target_stop[ci] = float(pos.stop)

            exec_px = np.where(np.isfinite(px_o) & (px_o > 0.0), px_o, last_px)
            # Mark PnL from previous close -> open[h] before rebalancing
            valid_open = (units != 0.0) & (last_px > 0.0) & (exec_px > 0.0)
            if np.any(valid_open):
                equity += float(np.sum(units[valid_open] * (exec_px[valid_open] - last_px[valid_open])))
                last_px[valid_open] = exec_px[valid_open]

            if equity <= 0.0:
                halted = True
                equity = max(equity, 1.0)
                target_w[:] = 0.0

            cur_notional = units * exec_px
            tgt_notional = target_w * equity
            delta_notional = tgt_notional - cur_notional

            # Participation cap: max 10% of 3-hour quote volume
            q3 = np.nansum(qvol_a[max(0, h - 3) : h], axis=0)
            cap_notional = np.where(np.isfinite(q3) & (q3 > 0.0), cap_frac * q3, 0.0)
            # Always allow exits/reductions even when liquidity drops
            reducing = (np.sign(delta_notional) == -np.sign(cur_notional)) & (np.abs(tgt_notional) < np.abs(cur_notional))
            trade_notional = np.where(
                (exec_px > 0.0) & (reducing | (cap_notional > 0.0)),
                np.where(reducing, delta_notional, np.clip(delta_notional, -cap_notional, cap_notional)),
                0.0,
            )
            traded_abs = float(np.sum(np.abs(trade_notional)))
            if equity > 0.0 and traded_abs > 0.0:
                cost_amt = traded_abs * fee_slip_rate
                equity -= cost_amt
                total_fill_cost += cost_amt / max(equity, 1.0)
                total_turnover += 0.5 * traded_abs / max(equity, 1.0)

            new_notional = cur_notional + trade_notional
            nonzero = (np.abs(new_notional) > 1e-6) & (exec_px > 0.0)
            units = np.where(nonzero, new_notional / np.where(exec_px > 0.0, exec_px, 1.0), 0.0)
            entry_px = np.where(nonzero, exec_px, 0.0)
            stop_dist = np.where(nonzero & (target_stop > 0.0), target_stop, np.where(nonzero, stop_dist, 0.0))
            last_px = np.where(exec_px > 0.0, exec_px, last_px)

            # Track realized book exposure stats
            if np.any(nonzero) and equity > 0.0:
                w_real = new_notional[nonzero] / equity
                gross_r = float(np.sum(np.abs(w_real)))
                net_r = abs(float(np.sum(w_real)))
                if gross_r > 1e-6:
                    max_abs_net = max(max_abs_net, net_r)
                    max_net_ratio = max(max_net_ratio, net_r / gross_r)
                    shares = np.abs(w_real) / gross_r
                    max_share = max(max_share, float(np.max(shares)))
                    min_breadth = min(min_breadth, float(1.0 / np.sum(shares**2)))

        # 3. Intrabar stop checks & mark-to-market to close[h]
        active = units != 0.0
        if np.any(active):
            active_hours += 1
            # Check longs stopped out
            longs = active & (units > 0.0) & (stop_dist > 0.0) & (entry_px > 0.0) & np.isfinite(px_lo)
            if np.any(longs):
                trig_px = entry_px * (1.0 - stop_dist)
                hit_l = longs & (px_lo <= trig_px)
                if np.any(hit_l):
                    # Gap-through-stop fills at min(open, trig_px)
                    fill_p = np.where(np.isfinite(px_o) & (px_o > 0.0), np.minimum(px_o, trig_px), trig_px)
                    pnl_l = units[hit_l] * (fill_p[hit_l] - last_px[hit_l])
                    not_l = np.abs(units[hit_l] * fill_p[hit_l])
                    cost_l = not_l * fee_slip_rate
                    equity += float(np.sum(pnl_l - cost_l))
                    total_fill_cost += float(np.sum(cost_l)) / max(equity, 1.0)
                    total_turnover += 0.5 * float(np.sum(not_l)) / max(equity, 1.0)
                    stop_hits += int(np.sum(hit_l))
                    units[hit_l] = 0.0
                    entry_px[hit_l] = 0.0
                    stop_dist[hit_l] = 0.0

            # Check shorts stopped out
            shorts = (units < 0.0) & (stop_dist > 0.0) & (entry_px > 0.0) & np.isfinite(px_hi)
            if np.any(shorts):
                trig_px = entry_px * (1.0 + stop_dist)
                hit_s = shorts & (px_hi >= trig_px)
                if np.any(hit_s):
                    fill_p = np.where(np.isfinite(px_o) & (px_o > 0.0), np.maximum(px_o, trig_px), trig_px)
                    pnl_s = units[hit_s] * (fill_p[hit_s] - last_px[hit_s])
                    not_s = np.abs(units[hit_s] * fill_p[hit_s])
                    cost_s = not_s * fee_slip_rate
                    equity += float(np.sum(pnl_s - cost_s))
                    total_fill_cost += float(np.sum(cost_s)) / max(equity, 1.0)
                    total_turnover += 0.5 * float(np.sum(not_s)) / max(equity, 1.0)
                    stop_hits += int(np.sum(hit_s))
                    units[hit_s] = 0.0
                    entry_px[hit_s] = 0.0
                    stop_dist[hit_s] = 0.0

            # Mark remaining open positions to close[h]
            rem = (units != 0.0) & np.isfinite(px_c) & (px_c > 0.0) & (last_px > 0.0)
            if np.any(rem):
                equity += float(np.sum(units[rem] * (px_c[rem] - last_px[rem])))
                last_px[rem] = px_c[rem]

            # 8h funding payment
            fr = fund_a[h]
            f_mask = (units != 0.0) & (fr != 0.0) & (last_px > 0.0)
            if np.any(f_mask):
                equity -= float(np.sum(units[f_mask] * last_px[f_mask] * fr[f_mask]))

        # Update last_px for flat symbols too so next rebalance has valid fallback
        valid_c = np.isfinite(px_c) & (px_c > 0.0)
        last_px[valid_c] = px_c[valid_c]

        # 4. 15% Account Drawdown Governor
        if equity > high_water:
            high_water = equity
        dd = max(0.0, 1.0 - equity / high_water) if high_water > 0.0 else 1.0
        if dd > max_dd:
            max_dd = dd
        if not halted and dd >= GOVERNOR_DD:
            halted = True
            # Liquidate immediately at close
            rem_not = float(np.sum(np.abs(units * last_px)))
            if rem_not > 0.0:
                equity -= rem_not * fee_slip_rate
                units[:] = 0.0
                entry_px[:] = 0.0
                stop_dist[:] = 0.0
        hourly_eq[h - i_start] = max(equity, 1.0)

    eq_s = pd.Series(hourly_eq, index=tape.hours[i_start:i_end])
    daily_eq = eq_s.resample("1D").last().dropna()
    daily_ret = daily_eq.pct_change().dropna()
    n_days = len(daily_ret)
    years = max(n_days / 365.0, 1e-6)
    net_ret = float(eq_s.iloc[-1] / 100_000.0 - 1.0)
    sd = float(daily_ret.std(ddof=1)) if n_days >= 5 else 0.0
    sharpe = float(daily_ret.mean() / sd * math.sqrt(365.0)) if sd > 1e-12 else 0.0
    ann_vol = float(sd * math.sqrt(365.0)) if n_days >= 5 else 0.0
    worst_day = float(daily_ret.min()) if n_days >= 1 else 0.0

    # Market beta vs equal-weight universe daily returns over same slice
    c_df = pd.DataFrame(close_a[i_start:i_end], index=tape.hours[i_start:i_end])
    mkt_d = c_df.resample("1D").last().pct_change().mean(axis=1).dropna()
    al = pd.concat([daily_ret, mkt_d], axis=1).dropna()
    if len(al) >= 15 and float(al.iloc[:, 1].var()) > 1e-12:
        beta = float(al.iloc[:, 0].cov(al.iloc[:, 1]) / al.iloc[:, 1].var())
    else:
        beta = 0.0

    # Per-fold breakdown if full 8-fold training window
    folds_out = []
    # V63: the 13-week breakdown is relative to the simulated window itself, so it follows the
    # wall on any tape instead of a hard-coded episode calendar.
    _n_blocks = int((end - start).days // 91)
    if _n_blocks >= 2:
        f0 = start
        for k in range(_n_blocks):
            fs = f0 + pd.Timedelta(days=91 * k)
            fe = f0 + pd.Timedelta(days=91 * (k + 1))
            fd = daily_ret.loc[(daily_ret.index >= fs) & (daily_ret.index < fe)]
            feq = eq_s.loc[(eq_s.index >= fs) & (eq_s.index < fe)]
            if len(fd) >= 10:
                fsd = float(fd.std(ddof=1))
                fsh = float(fd.mean() / fsd * math.sqrt(365.0)) if fsd > 1e-12 else 0.0
                fdd = float((1.0 - feq / feq.cummax()).max()) if len(feq) else 0.0
                fret = float((1.0 + fd).prod() - 1.0)
                folds_out.append(dict(fold=f"fold-{k+1}", sharpe=round(fsh, 3), ret=round(fret, 4), max_dd=round(fdd, 4)))

    return dict(
        days=n_days,
        net_return=round(net_ret, 5),
        annual_return=round((1.0 + net_ret) ** (1.0 / years) - 1.0 if net_ret > -0.99 else -1.0, 5),
        sharpe=round(sharpe, 3),
        ann_vol=round(ann_vol, 4),
        max_hourly_dd=round(max_dd, 4),
        worst_day=round(worst_day, 4),
        beta=round(beta, 3),
        ann_turnover=round(total_turnover / years, 2),
        ann_fill_cost=round(total_fill_cost / years, 4),
        max_abs_net=round(max_abs_net, 3),
        max_net_ratio=round(max_net_ratio, 3),
        min_breadth=round(min_breadth if min_breadth < 999.0 else 0.0, 2),
        max_share=round(max_share, 3),
        active_fraction=round(active_hours / max(1, i_end - i_start), 3),
        stop_hits=stop_hits,
        halted=halted,
        invalid_decisions=invalid_decisions,
        errors=errors,
        folds=folds_out,
        _daily_ret=daily_ret,
    )


def _judge_crisis(res: dict) -> str:
    if res.get("error") or res.get("halted") or res.get("invalid_decisions", 0) > 0:
        return "FAIL"
    if res["max_hourly_dd"] > 0.15 or res["worst_day"] < -0.06:
        return "FAIL"
    if res["max_hourly_dd"] > 0.10 or res["net_return"] < -0.08:
        return "WARN"
    return "PASS"


def _block_sign(daily, block_weeks: int = 13) -> dict:
    """P3 block-sign: fraction of non-overlapping ~block_weeks blocks with positive net."""
    if daily is None or len(daily) < 14:
        return dict(blocks=0, positive_fraction=None)
    ser = daily if isinstance(daily, pd.Series) else pd.Series(daily)
    n = len(ser)
    size = int(block_weeks * 7)
    rets = []
    for a in range(0, n, size):
        chunk = ser.iloc[a : a + size]
        if len(chunk) >= max(14, size // 3):
            rets.append(float(np.prod(1.0 + chunk.to_numpy(dtype=float)) - 1.0))
    if not rets:
        return dict(blocks=0, positive_fraction=None)
    return dict(
        blocks=len(rets),
        positive_fraction=round(sum(1 for r in rets if r > 0) / len(rets), 3),
        block_returns=[round(r, 4) for r in rets],
        worst_block_ret=round(min(rets), 4),
    )


def _basket_gross(tape: "_MarketTape", s0: pd.Timestamp, s1: pd.Timestamp) -> float:
    """Equal-weight hold return of the tape basket over [s0, s1) — the rally denominator."""
    close = tape.arrays["close"]
    i0 = int(tape.hours.searchsorted(pd.Timestamp(s0)))
    i1 = int(tape.hours.searchsorted(pd.Timestamp(s1)))
    i1 = max(i0 + 1, i1 - 1)
    c0, c1 = close[i0], close[i1]
    ok = np.isfinite(c0) & np.isfinite(c1) & (c0 > 0)
    if not ok.any():
        return 0.0
    return float(np.mean(c1[ok] / c0[ok] - 1.0))


def judge_rally(curve: dict, *, minimum_upside: float = 0.30, minimum_capture: float = 0.15) -> dict:
    """P6: a rally book must keep capturing upside (net of 2x costs) across the severity ladder.

    Defaults equal the frozen design floor (upside >= +30%, capture >= 0.15) so kit self-checks
    grade on exactly the same bar the final law applies — no softer practice exam.
    """
    qual = [c for c in curve.values() if float(c.get("basket_gross") or 0.0) >= minimum_upside]
    if not qual:
        return dict(status="insufficient", reason=f"no rung reached basket gross {minimum_upside}")
    caps = [
        x if np.isfinite(x := float(c.get("capture_2x") or 0.0)) else 0.0 for c in qual
    ]
    pts = sorted((float(c["basket_gross"]), float(c.get("capture_2x") or 0.0)) for c in qual)
    auc = 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        auc += (x1 - x0) * (y0 + y1) / 2.0
    worst = min(caps)
    return dict(
        status="passed" if worst >= minimum_capture else "failed",
        gap_to_floor=round(float(minimum_capture) - worst, 3),
        qualifying_rungs=len(qual),
        worst_capture_2x=round(worst, 3),
        mean_capture_2x=round(float(np.mean(caps)), 3),
        capture_auc=round(auc, 3),
        minimum_capture=minimum_capture,
    )


def _rally_summary(rally_curves: dict, *, minimum_upside: float = 0.30, minimum_capture: float = 0.15) -> dict:
    per_tape = {}
    for name, curve in rally_curves.items():
        per_tape[name] = judge_rally(curve, minimum_upside=minimum_upside, minimum_capture=minimum_capture)
    classes = {}
    for cls, names in RALLY_CLASSES.items():
        js = [per_tape[n] for n in names if n in per_tape]
        if not js:
            continue
        if any(j.get("status") == "insufficient" for j in js):
            status = "insufficient"
        elif all(j.get("status") == "passed" for j in js):
            status = "passed"
        else:
            status = "failed"
        classes[cls] = dict(
            status=status,
            worst_capture_2x=min(
                (j.get("worst_capture_2x") for j in js if j.get("worst_capture_2x") is not None), default=None
            ),
        )
    statuses = [j.get("status") for j in per_tape.values()]
    worst_all = min(
        (j.get("worst_capture_2x") for j in per_tape.values() if j.get("worst_capture_2x") is not None), default=None
    )
    mean_all = [j.get("mean_capture_2x") for j in per_tape.values() if j.get("mean_capture_2x") is not None]
    return dict(
        per_tape=per_tape,
        classes=classes,
        participation_pass=bool(statuses) and all(st == "passed" for st in statuses),
        worst_capture_2x=worst_all,
        mean_capture_2x=round(float(np.mean(mean_all)), 3) if mean_all else None,
        insufficient=sum(1 for st in statuses if st == "insufficient"),
    )


def _numeric_param_paths(cfg: dict, prefix: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], int | float]]:
    out = []
    for k, v in cfg.items():
        if k == "family" or isinstance(v, bool):
            continue
        if isinstance(v, (int, float)) and math.isfinite(float(v)):
            out.append((prefix + (k,), v))
        elif isinstance(v, dict):
            out.extend(_numeric_param_paths(v, prefix + (k,)))
    return out


def _set_path(cfg: dict, path: tuple[str, ...], val) -> dict:
    out = copy.deepcopy(cfg)
    cur = out
    for k in path[:-1]:
        cur = cur[k]
    cur[path[-1]] = val
    return out


def run_stress_lab(
    lane_dir: str | Path,
    *,
    training_root: str | Path | None = None,
    mode: str = "fast",
    plateau: bool = False,
    scenarios: list[str] | None = None,
    severities: tuple[float, ...] = (1.0,),
    draw: int | None = None,
    historical: bool = True,
    rally_severities: tuple[float, ...] | None = None,
    capacity_halvings: tuple[float, ...] | None = None,
) -> dict:
    """Run historical IS + unseen synthetic crisis suite (+ optional plateau check) on a lane.

    severities declares the ladder rungs; with more than one rung each scenario also produces a
    degradation curve (binary tape verdicts saturate — a uniform 10/10 PASS carries no signal,
    the slope across severity is the signal). draw re-rolls victims/anchors inside each scenario.
    """
    t0 = time.monotonic()
    lane = Path(lane_dir).resolve()
    strategy_path = lane / "strategy.py"
    config_path = lane / "configuration.json"
    if not strategy_path.is_file() or not config_path.is_file():
        return dict(error=f"missing strategy.py or configuration.json under {lane}")

    config = json.loads(config_path.read_text())
    mod = _load_strategy_module(strategy_path)
    tape = load_training_tape(training_root)

    # V63 wall geography: the lab's IS window is the mounted tape itself — the whole visible
    # slice, nothing past the wall (the harness clips the mount exactly at the wall).
    is_start = pd.Timestamp(tape.hours[0])
    is_end = pd.Timestamp(tape.hours[-1]) + pd.Timedelta(hours=1)

    report: dict = dict(
        schema="top40-v63-stress-lab-v2",
        lane=str(lane),
        mode=mode,
        is_window=f"{str(is_start)[:10]}..{str(is_end)[:10]}",
        training_cut=str(is_end),
        historical={},
        crises={},
        crisis_curves={},
        rally_curves={},
        plateau=None,
    )

    # 1. Historical 8-fold IS (1x & 2x) + equal-weight ablation excess
    if mode in ("fast", "full") and historical:
        h1 = simulate_tape(tape, mod, config, start=is_start, end=is_end, cost_multiplier=1.0)
        h2 = simulate_tape(tape, mod, config, start=is_start, end=is_end, cost_multiplier=2.0)

        # Risk-matched equal-weight baseline on same training window
        c_df = pd.DataFrame(tape.arrays["close"], index=tape.hours)
        ew_d = c_df.loc[(c_df.index >= is_start) & (c_df.index < is_end)].resample("1D").last().pct_change().mean(axis=1).dropna()
        b1 = h1.pop("_daily_ret")
        b2 = h2.pop("_daily_ret")
        al = pd.concat([b1, ew_d], axis=1).dropna()
        ann_excess = 0.0
        if len(al) >= 30 and float(al.iloc[:, 1].std(ddof=1)) > 1e-12:
            scale = float(al.iloc[:, 0].std(ddof=1) / al.iloc[:, 1].std(ddof=1))
            ann_excess = float((al.iloc[:, 0] - al.iloc[:, 1] * scale).mean() * 365.0)
        h1["ew_vol_matched_ann_excess"] = round(ann_excess, 4)

        # V63 wall geography: the bear regime spans the first four 13-week blocks (the 2022
        # downtrend under the new fold plan), not three.
        _bear_n = 4
        bear_sh_1x = (float(np.mean([f["sharpe"] for f in h1["folds"][:_bear_n]]))
                      if len(h1["folds"]) >= _bear_n else 0.0)
        bear_sh_2x = (float(np.mean([f["sharpe"] for f in h2["folds"][:_bear_n]]))
                      if len(h2["folds"]) >= _bear_n else 0.0)
        bear_dd_2x = (float(max(f["max_dd"] for f in h2["folds"][:_bear_n]))
                      if len(h2["folds"]) >= _bear_n else 0.0)
        h1["bear_fold_mean_sharpe"] = round(bear_sh_1x, 3)
        h2["bear_fold_mean_sharpe"] = round(bear_sh_2x, 3)
        h2["bear_fold_max_dd"] = round(bear_dd_2x, 4)
        h1["positive_folds"] = sum(1 for f in h1["folds"] if f["ret"] > 0)
        h2["positive_folds"] = sum(1 for f in h2["folds"] if f["ret"] > 0)
        report["historical"] = dict(cost_1x=h1, cost_2x=h2)

    # 1b. P4 capacity curve: re-run the historical window with the participation cap halved.
    #     Edge that dies when depth halves is a backtest artifact (rank input, not a hard gate).
    if capacity_halvings and historical:
        cap_curve: dict[str, dict] = {}
        for h in sorted((float(x) for x in capacity_halvings), reverse=True):
            rc = simulate_tape(
                tape, mod, config, start=is_start, end=is_end,
                cost_multiplier=1.0, cap_frac=0.10 * h,
            )
            cap_curve[str(h)] = dict(
                net_return=round(float(rc.get("net_return", 0.0)), 4),
                sharpe=round(float(rc.get("sharpe", 0.0)), 3),
                max_hourly_dd=round(float(rc.get("max_hourly_dd", 1.0)), 4),
            )
            rc.pop("_daily_ret", None)
            rc.pop("folds", None)
        report["capacity_curve"] = cap_curve

    # 2. Synthetic Unseen Market Conditions & Tail Disasters
    if scenarios is not None:
        chosen_crises = list(scenarios)
    elif mode == "fast":
        chosen_crises = [
            "synth_prolonged_bear",
            "synth_flash_crash_cascade",
            "synth_whipsaw_v_reversal",
            "synth_extended_chop",
            "synth_liquidity_crunch_3x",
            "synth_mirrored_bear_tape",
            "synth_grinding_altcoin_winter",
            "synth_carry_unwind_stagflation",
            "synth_real_episode_splice",
        ]
    else:
        chosen_crises = list(CRISIS_SCENARIOS)
    chosen_crises = [n for n in chosen_crises if n not in RALLY_SET]
    if mode == "plateau_only":
        chosen_crises = []
    if scenarios is not None:
        chosen_rallies = [n for n in scenarios if n in RALLY_SET]
    elif mode in ("fast", "full"):
        chosen_rallies = list(RALLY_SCENARIOS) if mode == "full" else [
            "synth_broad_momentum_rally",
            "synth_v_reversal_rebound",
        ]
    else:
        chosen_rallies = []
    rally_ladder = tuple(rally_severities) if rally_severities else (
        (0.33, 1.0, 2.0) if mode == "full" else (0.33, 1.0)
    )

    for name in chosen_crises:
        curve: dict[str, dict] = {}
        for sv in sorted(float(s) for s in severities):
            stape, s0, s1, sopts = build_synthetic_scenario(tape, name, severity=sv, draw=draw)
            res = simulate_tape(
                stape,
                mod,
                config,
                start=s0,
                end=s1,
                cost_multiplier=sopts["cost_multiplier"],
                delay_hours=sopts["delay_hours"],
                volume_multiplier=sopts["volume_multiplier"],
            )
            res["verdict"] = _judge_crisis(res)
            curve[str(sv)] = dict(
                verdict=res["verdict"],
                sharpe=round(float(res.get("sharpe", 0.0)), 3),
                net_return=round(float(res.get("net_return", 0.0)), 4),
                max_hourly_dd=round(float(res.get("max_hourly_dd", 1.0)), 4),
            )
            if abs(sv - 1.0) < 1e-9:
                if name in BEAR_SIGN_TAPES:
                    res["block_sign"] = _block_sign(res.get("_daily_ret"))
                res.pop("_daily_ret", None)
                res.pop("folds", None)
                report["crises"][name] = res
        if name not in report["crises"]:
            last = dict(curve[str(sorted(float(k) for k in curve)[-1])])
            report["crises"][name] = dict(last, ladder_only=True)
        report["crisis_curves"][name] = curve

    # 2b. P6 synthetic rally suite: capture curves on the severity ladder, at 1x AND 2x costs.
    for name in chosen_rallies:
        rcurve: dict[str, dict] = {}
        for sv in sorted(float(x) for x in rally_ladder):
            stape, s0, s1, sopts = build_synthetic_scenario(tape, name, severity=sv, draw=draw)
            gross = _basket_gross(stape, s0, s1)
            r1 = simulate_tape(
                stape, mod, config, start=s0, end=s1,
                cost_multiplier=sopts["cost_multiplier"],
                delay_hours=sopts["delay_hours"],
                volume_multiplier=sopts["volume_multiplier"],
            )
            r2 = simulate_tape(
                stape, mod, config, start=s0, end=s1,
                cost_multiplier=sopts["cost_multiplier"] * 2.0,
                delay_hours=sopts["delay_hours"],
                volume_multiplier=sopts["volume_multiplier"],
            )
            n1 = float(r1.get("net_return", 0.0))
            n2 = float(r2.get("net_return", 0.0))
            rcurve[str(sv)] = dict(
                basket_gross=round(gross, 4),
                net_1x=round(n1, 4),
                net_2x=round(n2, 4),
                sharpe_1x=round(float(r1.get("sharpe", 0.0)), 3),
                sharpe_2x=round(float(r2.get("sharpe", 0.0)), 3),
                max_hourly_dd=round(float(r2.get("max_hourly_dd", 1.0)), 4),
                capture_1x=round(n1 / gross, 3) if abs(gross) > 1e-6 else None,
                capture_2x=round(n2 / gross, 3) if abs(gross) > 1e-6 else None,
            )
            if abs(sv - 1.0) < 1e-9:
                rcurve[str(sv)]["block_sign"] = _block_sign(r1.get("_daily_ret"))
            r1.pop("_daily_ret", None)
            r1.pop("folds", None)
        report["rally_curves"][name] = rcurve
    if report["rally_curves"]:
        report["rally_summary"] = _rally_summary(report["rally_curves"])
        report["rally_ladder"] = sorted(float(x) for x in rally_ladder)

    report["ladder"] = sorted(float(s) for s in severities)
    report["draw"] = draw
    if len(report["ladder"]) > 1:
        slopes: dict[str, float] = {}
        breach: dict[str, float | None] = {}
        for name, curve in report["crisis_curves"].items():
            svs = sorted(float(k) for k in curve)
            if len(svs) >= 2:
                slopes[name] = round(
                    (curve[str(svs[-1])]["sharpe"] - curve[str(svs[0])]["sharpe"])
                    / (svs[-1] - svs[0]),
                    3,
                )
            fails = [s for s in svs if curve[str(s)]["verdict"] == "FAIL"]
            breach[name] = fails[0] if fails else None
        report["crisis_curves_summary"] = dict(
            slopes=slopes,
            breach_severity=breach,
            mean_slope=round(float(np.mean(list(slopes.values()))), 3) if slopes else None,
            worst_slope=round(float(np.min(list(slopes.values()))), 3) if slopes else None,
        )

    verdicts = [v["verdict"] for v in report["crises"].values()]
    report["crisis_summary"] = dict(
        total=len(verdicts),
        passed=sum(1 for v in verdicts if v == "PASS"),
        warned=sum(1 for v in verdicts if v == "WARN"),
        failed=sum(1 for v in verdicts if v == "FAIL"),
        max_crisis_dd=round(max((v["max_hourly_dd"] for v in report["crises"].values()), default=0.0), 4),
        worst_crisis_sharpe=round(min((v["sharpe"] for v in report["crises"].values()), default=0.0), 3),
        worst_crisis_name=min(report["crises"], key=lambda k: report["crises"][k]["sharpe"]) if report["crises"] else None,
        all_survived=all(v != "FAIL" for v in verdicts),
    )

    # 3. Parameter-neighbor plateau stability (+-20% around every numeric parameter at 2x costs)
    if plateau:
        base_2x = (
            report["historical"]["cost_2x"]["sharpe"]
            if "cost_2x" in report["historical"]
            else simulate_tape(tape, mod, config, start=is_start, end=is_end, cost_multiplier=2.0)["sharpe"]
        )
        neighbors = []
        brittle = []
        for path, val in _numeric_param_paths(config):
            key_s = ".".join(path)
            for mult in (0.80, 1.20):
                if isinstance(val, int):
                    nval = max(1, int(round(val * mult)))
                    if nval == val:
                        nval = max(1, val + (1 if mult > 1 else -1))
                else:
                    nval = round(float(val) * mult, 6)
                ncfg = _set_path(config, path, nval)
                nres = simulate_tape(tape, mod, ncfg, start=is_start, end=is_end, cost_multiplier=2.0)
                nsh = float(nres.get("sharpe", -9.0))
                neighbors.append(dict(param=key_s, mult=mult, value=nval, sharpe_2x=round(nsh, 3), max_dd=nres.get("max_hourly_dd")))
                if base_2x > 0.30 and (base_2x - nsh) / max(abs(base_2x), 0.5) > 0.35:
                    brittle.append(f"{key_s}={nval} (2xSh {nsh:+.2f} vs base {base_2x:+.2f})")
        shs = [n["sharpe_2x"] for n in neighbors]
        report["plateau"] = dict(
            base_sharpe_2x=round(base_2x, 3),
            min_neighbor_2x=round(min(shs), 3) if shs else None,
            median_neighbor_2x=round(float(np.median(shs)), 3) if shs else None,
            brittle_params=brittle,
            stable=len(brittle) == 0,
            neighbors=neighbors,
        )

    report["elapsed_seconds"] = round(time.monotonic() - t0, 1)
    return report


def adversarial_margin(
    lane_dir: str | Path,
    *,
    training_root: str | Path | None = None,
    draws: int = 12,
    severities: tuple[float, ...] = (1.0, 1.5, 2.0),
    scenarios: list[str] | None = None,
    seed: int = 0,
) -> dict:
    """Search the declared scenario envelope for the book's worst plausible tape.

    Instead of trusting fixed tapes, sample (scenario, severity, draw) deterministically and
    report the minimum margin to a FAIL breach. This is the anti-checkbox number: surviving a
    tape by 0.001 means nothing; the margin says how far the edge actually sits from the cliff.
    """
    t0 = time.monotonic()
    lane = Path(lane_dir).resolve()
    strategy_path = lane / "strategy.py"
    config_path = lane / "configuration.json"
    if not strategy_path.is_file() or not config_path.is_file():
        return dict(error=f"missing strategy.py or configuration.json under {lane}")
    config = json.loads(config_path.read_text())
    mod = _load_strategy_module(strategy_path)
    tape = load_training_tape(training_root)
    pool = [n for n in (list(scenarios) if scenarios else list(CRISIS_SCENARIOS)) if n not in RALLY_SET]
    if not pool:
        pool = ["synth_prolonged_bear", "synth_flash_crash_cascade"]
    ladder = sorted(float(s) for s in severities)
    rng = np.random.default_rng(7000 + int(seed))
    worst = None
    rows = []
    for k in range(max(1, int(draws))):
        scen = pool[int(rng.integers(0, len(pool)))]
        sv = ladder[int(rng.integers(0, len(ladder)))]
        dr = int(rng.integers(0, 100_000))
        stape, s0, s1, sopts = build_synthetic_scenario(tape, scen, severity=sv, draw=dr)
        res = simulate_tape(
            stape, mod, config, start=s0, end=s1,
            cost_multiplier=sopts["cost_multiplier"],
            delay_hours=sopts["delay_hours"],
            volume_multiplier=sopts["volume_multiplier"],
        )
        res.pop("_daily_ret", None)
        res.pop("folds", None)
        verdict = _judge_crisis(res)
        if res.get("error") or res.get("halted") or res.get("invalid_decisions", 0) > 0:
            margin = -1.0
        else:
            margin = min(
                0.15 - float(res["max_hourly_dd"]),
                float(res["worst_day"]) + 0.06,
                float(res["net_return"]) + 0.08,
            )
        row = dict(scenario=scen, severity=sv, draw=dr, verdict=verdict,
                   margin=round(float(margin), 4), sharpe=float(res.get("sharpe", 0.0)),
                   max_hourly_dd=float(res.get("max_hourly_dd", 1.0)))
        rows.append(row)
        if worst is None or row["margin"] < float(worst["margin"]):
            worst = row
    return dict(
        schema="top40-v63-adversarial-margin-v1",
        lane=str(lane),
        pool=pool,
        severities=ladder,
        draws=len(rows),
        seed=int(seed),
        worst=worst,
        margin_to_breach=None if worst is None else worst["margin"],
        fail_fraction=round(
            sum(1 for r in rows if r["verdict"] == "FAIL") / max(1, len(rows)), 3),
        rows=rows,
        elapsed_seconds=round(time.monotonic() - t0, 1),
    )


def format_report(rep: dict) -> str:
    if rep.get("error"):
        return f"STRESS LAB ERROR: {rep['error']}"
    lines = [
        f"=== V63 MARKET-CONDITION & UNSEEN-CRISIS STRESS LAB ({rep['mode']}, {rep['elapsed_seconds']}s) ===",
    ]
    hist = rep.get("historical") or {}
    if "cost_1x" in hist and "cost_2x" in hist:
        h1, h2 = hist["cost_1x"], hist["cost_2x"]
        lines += [
            "",
            f"1. Historical IS Walk-Forward ({rep.get('is_window', 'clipped training')}, clipped training only):",
            f"   1x cost: Sh={h1['sharpe']:+.2f} ret={h1['net_return']*100:+.1f}% vol={h1['ann_vol']*100:.1f}% "
            f"DD={h1['max_hourly_dd']*100:.2f}% worstDay={h1['worst_day']*100:+.2f}% beta={h1['beta']:+.2f} "
            f"folds+={h1['positive_folds']}/{len(h1['folds'])} bearSh={h1['bear_fold_mean_sharpe']:+.2f} EW_excess={h1['ew_vol_matched_ann_excess']*100:+.1f}%/yr",
            f"   2x cost: Sh={h2['sharpe']:+.2f} ret={h2['net_return']*100:+.1f}% DD={h2['max_hourly_dd']*100:.2f}% "
            f"turn={h2['ann_turnover']:.1f}x fill={h2['ann_fill_cost']*100:.2f}%/yr folds+={h2['positive_folds']}/{len(h2['folds'])} "
            f"bearSh={h2['bear_fold_mean_sharpe']:+.2f} bearDD={h2['bear_fold_max_dd']*100:.2f}%",
            f"   Exposure: max|net|={h1['max_abs_net']:.2f} max|net|/g={h1['max_net_ratio']:.2f} "
            f"minBreadth={h1['min_breadth']:.1f} maxShare={h1['max_share']:.2f} stops={h1['stop_hits']} halted={h1['halted']}",
        ]
    crises = rep.get("crises") or {}
    if crises:
        cs = rep["crisis_summary"]
        lines += [
            "",
            f"2. Synthetic Unseen Market Conditions & Tail Disasters ({cs['passed']}/{cs['total']} PASS, {cs['warned']} WARN, {cs['failed']} FAIL):",
            f"   {'scenario':28} {'Sh':>6} {'Ret%':>7} {'HrDD%':>6} {'WDay%':>7} {'Beta':>6} {'Halt':>5} {'Verdict':>7}",
        ]
        for name, v in crises.items():
            lines.append(
                f"   {name:28} {v['sharpe']:+6.2f} {v['net_return']*100:+6.2f}% "
                f"{v['max_hourly_dd']*100:5.2f}% {v['worst_day']*100:+6.2f}% "
                f"{v['beta']:+6.2f} {str(v['halted']):>5} {v['verdict']:>7}"
                + (f"  blocks+={v['block_sign']['positive_fraction']}" if v.get("block_sign") else "")
            )
    rc = rep.get("rally_curves") or {}
    if rc:
        rs = rep.get("rally_summary") or {}
        lines += ["", "2b. Synthetic Rally Participation (P6 floor: capture_2x >= 0.15 where gross >= +30%):"]
        for rname, curve in rc.items():
            for rung in sorted(curve, key=float):
                c = curve[rung]
                lines.append(
                    f"   {rname:28} rung {rung:>4} gross={c['basket_gross']*100:+6.1f}% "
                    f"cap1x={c['capture_1x']} cap2x={c['capture_2x']}"
                )
        cls = rs.get("classes") or {}
        if cls:
            lines.append(
                "   classes: " + ", ".join(f"{k}:{v.get('status')}" for k, v in cls.items())
                + f"  participation_pass={rs.get('participation_pass')}"
            )
    cc = rep.get("capacity_curve")
    if cc:
        lines.append(
            "2c. Capacity (P4, rank-only): "
            + " / ".join(f"{h}x-depth Sh={cc[h]['sharpe']}" for h in sorted(cc, key=float, reverse=True))
        )
    plat = rep.get("plateau")
    if plat:
        lines += [
            "",
            f"3. Parameter Plateau Stability (+-20% @ 2x cost): base={plat['base_sharpe_2x']:+.2f} "
            f"min={plat['min_neighbor_2x']:+.2f} med={plat['median_neighbor_2x']:+.2f} stable={plat['stable']}",
        ]
        if plat["brittle_params"]:
            lines.append("   BRITTLE PARAMS: " + "; ".join(plat["brittle_params"][:5]))
    return "\n".join(lines)


def rally_curve_report(
    lane: str | Path,
    *,
    training_root: str | Path | None = None,
    names: list[str],
    ladder: tuple[float, ...] = (0.33, 1.0, 2.0),
    draw: int | None = None,
) -> dict:
    """P6/P9: per-rally participation curve as a standalone JSON report (no historical replay)."""
    rep2 = run_stress_lab(
        lane,
        training_root=training_root,
        mode="fast",
        scenarios=list(names),
        severities=(1.0,),
        draw=draw,
        historical=False,
        rally_severities=tuple(ladder),
    )
    out = dict(schema="top40-v63-rally-curve-v1", draw=draw, curves=rep2.get("rally_curves", {}))
    out["summary"] = rep2.get("rally_summary")
    if rep2.get("error"):
        out["error"] = rep2["error"]
    return out


def selftest_report(lane_dir: str | Path, *, training_root: str | Path | None = None) -> dict:
    # V63 wall law: the organizer (and the team, preemptively) replays the lane's DECLARED
    # generalization split with this lab's own engine, so the self-test claim is checkable
    # without executing any team-authored test code. SPLIT.json names a test window strictly
    # inside the visible slice; SELF_TEST.json carries the team's claimed net_sharpe for it.
    lane = Path(lane_dir).resolve()
    strategy_path = lane / "strategy.py"
    config_path = lane / "configuration.json"
    split_path = lane / "SPLIT.json"
    claim_path = lane / "SELF_TEST.json"
    if not strategy_path.is_file() or not config_path.is_file():
        return dict(error="missing strategy.py or configuration.json")
    if not split_path.is_file():
        return dict(error="missing SPLIT.json")
    try:
        split = json.loads(split_path.read_text())
        s0 = pd.Timestamp(split["test_start"])
        s1 = pd.Timestamp(split["test_end"])
    except Exception as exc:
        return dict(error=f"unreadable SPLIT.json: {type(exc).__name__}: {exc}")
    if s1 <= s0:
        return dict(error="SPLIT.json test_end must follow test_start")
    config = json.loads(config_path.read_text())
    mod = _load_strategy_module(strategy_path)
    tape = load_training_tape(training_root)
    tape_start = pd.Timestamp(tape.hours[0])
    tape_end = pd.Timestamp(tape.hours[-1]) + pd.Timedelta(hours=1)
    if s0 < tape_start or s1 > tape_end:
        return dict(error="declared split lies outside the mounted visible slice")
    r1 = simulate_tape(tape, mod, config, start=s0, end=s1, cost_multiplier=1.0)
    r2 = simulate_tape(tape, mod, config, start=s0, end=s1, cost_multiplier=2.0)
    r1.pop("_daily_ret", None)
    r2.pop("_daily_ret", None)
    claimed: float | None = None
    if claim_path.is_file():
        try:
            claimed = float(json.loads(claim_path.read_text())["net_sharpe"])
        except Exception:
            claimed = None
    replay_1x = float(r1.get("sharpe", -9.0))
    return dict(
        schema="top40-v63-selftest-replay-v1",
        split=dict(test_start=str(s0)[:10], test_end=str(s1)[:10]),
        replay_sharpe_1x=round(replay_1x, 3),
        replay_sharpe_2x=round(float(r2.get("sharpe", -9.0)), 3),
        replay_max_dd=r1.get("max_hourly_dd"),
        replay_ann_turnover=r1.get("ann_turnover"),
        claimed_net_sharpe=claimed,
        integrity_delta=None if claimed is None else round(abs(claimed - replay_1x), 4),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", type=Path, nargs="?", default=Path("."))
    parser.add_argument("--training", type=Path, default=None)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--fast", action="store_true", help="IS 1x/2x + 6 core unseen crisis scenarios")
    group.add_argument("--full", action="store_true", help="IS 1x/2x + all 10 unseen crisis scenarios")
    group.add_argument("--crisis-only", action="store_true", help="all 10 unseen crisis scenarios only")
    parser.add_argument("--plateau", action="store_true", help="run +-20% parameter plateau stability audit")
    group.add_argument("--plateau-only", action="store_true",
                       help="parameter plateau stability audit only (no crisis/historical sims)")
    group.add_argument("--selftest", action="store_true",
                       help="replay the lane's declared SPLIT.json test window (self-test honesty audit)")
    parser.add_argument("--scenario", action="append", default=None, help="specific synthetic scenario(s)")
    parser.add_argument("--severity", action="append", type=float, default=None,
                        help="severity ladder rung (repeatable, e.g. --severity 1 --severity 1.5 --severity 2)")
    parser.add_argument("--draw", type=int, default=None, help="re-roll victims/anchors inside scenarios")
    parser.add_argument("--adversarial", type=int, default=0, metavar="N",
                        help="run N randomized worst-margin envelope probes instead of the fixed suite")
    parser.add_argument("--seed", type=int, default=0, help="organizer seed for --adversarial")
    parser.add_argument("--json", type=Path, default=None, help="optional JSON output path")
    parser.add_argument("--rally-curve", action="append", default=None, metavar="NAME",
                        help="P6 participation curve for rally tape(s); pair with --ladder/--draw")
    parser.add_argument("--ladder", type=float, action="append", default=None, metavar="SEV",
                        help="rally severity ladder for --rally-curve (e.g. 0.33 1.0 2.0)")
    parser.add_argument("--capacity", action="store_true",
                        help="P4: add capacity curve (participation-cap halvings 1.0/0.5/0.25)")
    args = parser.parse_args(argv)

    if args.selftest:
        rep = selftest_report(args.lane, training_root=args.training)
        print(json.dumps(rep, indent=2, sort_keys=True, default=str))
        if args.json:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(json.dumps(rep, indent=2, sort_keys=True, default=str) + "\n")
        return 1 if rep.get("error") else 0

    if args.adversarial > 0:
        rep = adversarial_margin(
            args.lane,
            training_root=args.training,
            draws=args.adversarial,
            severities=tuple(args.severity) if args.severity else (1.0, 1.5, 2.0),
            scenarios=args.scenario,
            seed=args.seed,
        )
        print(json.dumps(rep, indent=2, sort_keys=True, default=str))
        if args.json:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(json.dumps(rep, indent=2, sort_keys=True, default=str) + "\n")
        return 1 if rep.get("error") else 0

    if args.rally_curve:
        rep = rally_curve_report(
            args.lane,
            training_root=args.training,
            names=args.rally_curve,
            ladder=tuple(args.ladder) if args.ladder else (0.33, 1.0, 2.0),
            draw=args.draw,
        )
        print(json.dumps(rep, indent=2, sort_keys=True, default=str))
        if args.json:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(json.dumps(rep, indent=2, sort_keys=True, default=str) + "\n")
        return 1 if rep.get("error") else 0

    mode = ("full" if args.full else ("crisis_only" if args.crisis_only
              else ("plateau_only" if args.plateau_only else "fast")))
    rep = run_stress_lab(
        args.lane,
        training_root=args.training,
        mode=mode,
        plateau=args.plateau or args.plateau_only,
        scenarios=args.scenario,
        severities=tuple(args.severity) if args.severity else (1.0,),
        draw=args.draw,
        capacity_halvings=(1.0, 0.5, 0.25) if args.capacity else None,
    )
    print(format_report(rep))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(rep, indent=2, sort_keys=True, default=str) + "\n")
    return 1 if rep.get("error") or not (rep.get("crisis_summary") or {}).get("all_survived", True) else 0


if __name__ == "__main__":
    raise SystemExit(main())
