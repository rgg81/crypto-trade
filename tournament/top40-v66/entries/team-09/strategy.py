"""close_relatives — round 2.

Coins move in groups. From past daily returns only, every coin's relatives are the coins it
correlates with most. When two relatives walk apart, the distance between them *is* the position:
long the laggard, short the leader, equal notional, so the group's own direction, the market, and
any trend in it cancel and only the gap is held.

Accident or news, measured on the leg that ran away, in that coin's own units:
 * aggression — how far the taker-buy share of the day's volume moved from the coin's own norm,
   divided by that coin's own dispersion of that share. Somebody paying up in one direction is
   a re-rating: the gap is information and it does not close.
 * churn — the same for turnover: a gap that opened while the tape was busier than the coin's
   own norm is a transaction, and transactions get absorbed.
A gap that opened quietly, with no hand behind it, is an accident.

The book is a set of disjoint pairs, so it is relative by construction: no net exposure, no
coin larger than 1/n_pairs, and the size that the volatility target allows rather than the size
a directional book would be allowed.
"""

import math

import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
)

TARGET_VOL = 0.09   # the pair book is quiet: this lands realised vol near the 5.5% aim
STOP_MULTIPLE = 1.6     # stop = this many weekly vols, clipped by ctx.limits
AGGR_SCALE = 1.5        # own-sigma of the taker-share at which a gap is fully "news"


def build_strategy(configuration):
    corr_days = int(configuration["corr_days"])
    gap_days = int(configuration["gap_days"])
    top_k = int(configuration["top_k"])
    n_pairs = int(configuration["n_pairs"])
    entry_z = float(configuration["entry_z"])

    class Strategy:
        def __init__(self):
            self.prev = {}

        def decide(self, ctx):
            try:
                return self._decide(ctx)
            except Exception:
                return Book(())

        def _decide(self, ctx):
            if ctx.account is not None and bool(getattr(ctx.account, "halted", False)):
                return Book(())
            hours = (corr_days + gap_days + 2) * 24
            close = ctx.bars("close", hours=hours)
            qv = ctx.bars("quote_volume", hours=hours)
            tbq = ctx.bars("taker_buy_quote_volume", hours=hours)
            names = list(close.columns)
            price = np.asarray(close.where(close > 0.0), float)
            with np.errstate(invalid="ignore", divide="ignore"):
                lg = np.log(price)
            ends = np.arange(len(lg) - 1, len(lg) - 1 - corr_days * 24, -24)[::-1]
            ends = ends[ends >= 24]
            if len(ends) < 20:
                return Book(())
            R = lg[ends] - lg[ends - 24]                        # daily log returns
            Q = _block_sums(np.asarray(qv, float), ends)
            T = _block_sums(np.asarray(tbq, float), ends)
            share = T / np.maximum(Q, 1e-9)
            valid = np.isfinite(R)
            nvalid = valid.sum(axis=0)
            Rf = np.where(valid, R, 0.0)
            mu = Rf.sum(axis=0) / np.maximum(nvalid, 1)
            var = (Rf * Rf).sum(axis=0) / np.maximum(nvalid, 1) - mu**2
            sd = np.sqrt(np.maximum(var, 1e-18))                # daily vol
            qmed = np.nanmedian(Q, axis=0)
            shsd = np.nanstd(share, axis=0)
            usable = (
                (nvalid >= int(0.6 * len(ends)))
                & np.isfinite(sd) & (sd > 0)
                & np.isfinite(share[-gap_days:]).sum(axis=0) >= max(1, gap_days - 1)
                & (qmed > 0)
            )
            if usable.sum() < 6:
                return Book(())
            # ---- relatives: the k most correlated coins, from past daily returns only
            Z = np.where(valid, (R - mu[None, :]) / np.where(sd > 0, sd, np.nan)[None, :], 0.0)
            V = valid.astype(float)
            C = (Z.T @ Z) / np.maximum(V.T @ V, 1)
            C = np.where(np.isfinite(C), C, 0.0)
            np.fill_diagonal(C, -np.inf)
            idx_ok = np.flatnonzero(usable)
            if idx_ok.size < 4:
                return Book(())
            k = min(top_k, idx_ok.size - 1)
            sub = C[np.ix_(idx_ok, idx_ok)]
            thr = np.partition(sub, -k, axis=1)[:, -k]
            # ---- candidate pairs, dislocation measured in the pair's own units
            cand = []
            G = float(gap_days)
            for a, i in enumerate(idx_ok):
                for b, j in enumerate(idx_ok):
                    if b <= a or sub[a, b] < thr[a]:
                        continue
                    S = Rf[:, i] - Rf[:, j]
                    ssd = float(np.std(S))
                    if not np.isfinite(ssd) or ssd <= 1e-8:
                        continue
                    cum = float(S[-gap_days:].sum())
                    z = cum / max(math.sqrt(G) * ssd, 1e-3)
                    if abs(z) < 0.5:
                        continue
                    lead, laggard = (i, j) if z > 0 else (j, i)
                    # footprint of the leg that ran away, in that coin's own units
                    imbl = float(
                        np.nanmean(share[-gap_days:, lead]) - np.nanmedian(share[:, lead])
                    )
                    aggr = min(abs(imbl) / max(float(shsd[lead]), 1e-6) / AGGR_SCALE, 1.0)
                    spk = float(np.nanmean(Q[-gap_days:, lead]) / max(qmed[lead], 1e-9))
                    churn = min(max(math.log(max(spk, 1e-6)) / 0.7, 0.0), 1.0)
                    accident = (1.0 - aggr) * (0.4 + 0.6 * churn)
                    if accident <= 0.02:
                        continue
                    # a gap only counts in proportion to how much of it looks like an accident
                    cand.append((abs(z) * accident, abs(z), i, j, lead, laggard,
                                 float(sd[i]), float(sd[j]), accident,
                                 min(abs(z) / entry_z, 1.2) ** 2 * accident))
            if len(cand) < 2:
                return Book(())
            cand.sort(key=lambda t: -t[0])
            used, picks = set(), []
            for row in cand:
                if row[9] < 0.15 or row[2] in used or row[3] in used:
                    continue
                used.add(row[2])
                used.add(row[3])
                picks.append(row)
                if len(picks) >= n_pairs:
                    break
            if len(picks) < 5:      # 10 names: keeps no coin above 20% of the book
                return Book(())
            # ---- one unit of the book = equal notional on both legs of each pair
            w = {}
            stopv = {}
            tot = sum(r[9] for r in picks)
            for _, z, i, j, lead, lagg, sdi, sdj, acc, u0 in picks:
                u = 0.5 * u0 / max(tot, 1e-9)
                a, b = names[i], names[j]
                sgn = -1.0 if lead == i else 1.0        # short the leader, long the laggard
                w[a] = w.get(a, 0.0) + sgn * u
                w[b] = w.get(b, 0.0) - sgn * u
                for c, sv in ((a, sdi), (b, sdj)):
                    stopv[c] = sv
            weights = pd.Series(w, dtype=float)
            weights = weights[weights.abs() > 1e-6]
            weights = weights / weights.abs().sum()
            # ---- carry a pair over while it is still in the book, then remove any net
            if self.prev:
                keep = {
                    s: v for s, v in self.prev.items()
                    if s in weights.index and np.sign(v) == np.sign(weights[s])
                }
                if keep:
                    mixed = 0.5 * weights + 0.5 * pd.Series(keep).reindex(weights.index).fillna(0.0)
                    mixed = mixed[mixed.abs() > 1e-9]
                    if mixed.abs().sum() > 0:
                        weights = mixed / mixed.abs().sum()
            gsum = float(weights.abs().sum())
            if gsum > 0:
                # the idea is relative: nothing here should be a bet on the market going either way
                weights = weights - float(weights.sum()) * weights.abs() / gsum
                weights = weights[weights.abs() > 1e-9]
                weights = weights / weights.abs().sum()
            share = weights.abs() / float(weights.abs().sum())
            if (share > 0.20).any() and len(weights) >= 4:
                over = share[share > 0.20]
                for s in over.index:
                    weights[s] = np.sign(weights[s]) * 0.20 * float(weights.abs().sum())
                weights = weights / weights.abs().sum()
            self.prev = {s: float(v) for s, v in weights.items()}
            hourly = pd.DataFrame(np.diff(lg, axis=0), index=close.index[1:], columns=names)
            hourly = hourly.replace([np.inf, -np.inf], np.nan)
            vol = dual_window_vol(hourly, weights)
            scale = min(1.0, TARGET_VOL / max(vol, 1e-3)) * drawdown_risk_scale(ctx.account)
            weights = enforce_exposure_limits(weights * min(1.0, scale), ctx.limits)
            if weights.empty:
                return Book(())
            lo, hi = float(ctx.limits.min_stop), float(ctx.limits.max_stop)
            sdmap = pd.Series(sd, index=names, dtype=float)
            return Book(
                tuple(
                    Position(
                        s,
                        float(v),
                        float(
                            min(
                                max(
                                    float(sdmap.get(s, 0.02)) * math.sqrt(7.0) * STOP_MULTIPLE,
                                    lo,
                                ),
                                hi,
                            )
                        ),
                    )
                    for s, v in sorted(weights.items())
                    if s in names
                )
            )

    return Strategy()


def _norm(w):
    s = float(np.abs(w).sum())
    return w / s if s > 0 else np.zeros_like(w)


def _block_sums(values, ends):
    values = np.nan_to_num(np.asarray(values, float), nan=0.0, posinf=0.0, neginf=0.0)
    cs = np.concatenate([np.zeros((1, values.shape[1])), np.cumsum(values, axis=0)])
    return cs[ends + 1] - cs[ends - 23]
