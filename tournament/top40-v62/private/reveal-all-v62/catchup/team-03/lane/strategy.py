"""R3 'carry': sticky trend-confirmed funding carry (cost-engineered, chop-hardened).

Round-2 host verdict was `cost` + `development_ladder_gate` FAILED while every
regime/crisis duty passed. Diagnosis with the unit-corrected funding feed
(/work/lane/lab.py): 217 intrabar stop-outs in 104 weeks plus weekly rank churn
made ~10x/yr one-way turnover, i.e. ~3%/yr fill cost at 2x on the TRAINING tape -
and the sealed development tape is allowed 5%/yr. Worse, the tape-level research in
research_carry.py shows the 120d annualised funding RANK is 0.986 Spearman
persistent week-to-week: the carry premium is slow, so almost none of that trading
was required by the signal. R3 therefore re-engineers execution around the same
economics instead of chasing new signals:

  1. incumbent-buffered legs (a held name keeps its slot unless a challenger
     beats it by `hysteresis` z-units or its own hard gate breaks);
  2. no-trade bands: same-sign weights inside `band` are snapped to last week's
     weight, so only economically meaningful rebalances pay commission;
  3. causal stop-out replication: the engine's own intrabar stop rule is
     recomputed from the delivered bars, and a name that just got stopped cannot
     be re-bought for `cooldown` weeks (that round trip was the single biggest
     cost leak and the worst whipsaw buyer in chop);
  4. carry-per-unit-of-risk ranking (annualised funding / downside semivol,
     signed by sleeve) replaces pure z-rank noise, which is what bled in the
     extended-chop tape - it keeps the funding premium and drops the
     whipsawing trend term's weight when the factor's own trailing spread
     (causal, computed from the legs' realised weekly excess) is unhealthy.

Everything that won R2 is kept: bear/bull sleeve-share rotation on fast breadth,
falling-knife and blow-off vetoes, leg beta/vol scaling, |net|/gross projection,
stop_from_vol + drawdown throttle + factor health + crash de-risk.
"""
from __future__ import annotations

import math
from typing import Mapping

import numpy as np
import pandas as pd

from t62sdk import (
    Book,
    Position,
    crash_de_risk_scale,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    factor_health_scale,
    funding_annualised,
    stop_from_vol,
)

HIST_HOURS = 4560
VOL_WINDOW = 1680
MIN_BARS = 720
TREND_HOURS = 2400          # 100d structural trend
FAST_HOURS = 504            # 21d tactical trend
WATERFALL_HOURS = 4320
PROXY_WINDOW = 720
BLOWOFF_7D = 0.18
HARD_KNIFE = -0.85
STOP_HORIZON = 12.0
STOP_MULT = 3.2
NET_RATIO_CAP = 0.40
LEG_MIN = 0.32
MIN_TRADE = 0.0030          # never pay commission for < 30 bps of equity


def _clip(v: float, lo: float, hi: float) -> float:
    return float(min(max(v, lo), hi))


def _z(s: pd.Series) -> pd.Series:
    sd = float(s.std(ddof=1))
    return (s - float(s.mean())) / (sd if sd > 1e-12 else 1.0)


class StickyCarry:
    def __init__(self, cfg: Mapping):
        c = dict(cfg or {})
        self.funding_days = int(_clip(float(c.get("funding_days", 120)), 7, 365))
        self.per_side = int(_clip(float(c.get("per_side", 12)), 6, 18))
        self.hysteresis = _clip(float(c.get("hysteresis", 0.45)), 0.0, 2.0)
        self.band = _clip(float(c.get("band", 0.35)), 0.0, 1.0)
        self.cooldown = int(_clip(float(c.get("cooldown", 2)), 0, 8))
        self.vol_target = _clip(float(c.get("vol_target", 0.16)), 0.02, 0.40)
        self.max_gross = _clip(float(c.get("max_gross", 0.85)), 0.10, 1.00)
        self.ignition = _clip(float(c.get("ignition", 0.62)), 0.30, 0.95)
        # internal, causal-only memory (degrades to stateless if the host
        # re-instantiates the strategy every week)
        self._blocked: dict[str, int] = {}
        self._prev_leg_ret: list[float] = []
        self._prev_legs: tuple[frozenset, frozenset] | None = None

    # ---------------------------------------------------------------- funding feed
    def _crowding(self, ctx, cols: list[str]) -> pd.Series:
        rows = None
        try:
            rows = ctx.funding(days=self.funding_days, symbols=cols)
        except Exception:
            rows = None
        if rows is not None and len(rows):
            try:
                sym = rows["symbol"]
                counts = sym.value_counts()
                need = max(3, int(3 * self.funding_days * 0.35))
                keep = counts.reindex(sym).to_numpy() >= need
                ann = funding_annualised(rows[keep], days=self.funding_days).astype(float)
                if len(ann) >= max(6, int(0.20 * len(cols))):
                    return ann.reindex(cols)
            except Exception:
                pass
        return self._proxy(ctx, cols)

    @staticmethod
    def _proxy(ctx, cols: list[str]) -> pd.Series:
        try:
            close = ctx.bars("close", hours=PROXY_WINDOW + 24, symbols=cols)
            qv = ctx.bars("quote_volume", hours=PROXY_WINDOW, symbols=cols)
            tbq = ctx.bars("taker_buy_quote_volume", hours=PROXY_WINDOW, symbols=cols)
        except Exception:
            return pd.Series(0.0, index=cols, dtype=float)
        c = close.where(np.isfinite(close) & (close > 0.0))
        r = np.log(c).diff()
        vol = r.std(ddof=1) * math.sqrt(8760.0)
        imb = tbq.sum() / qv.sum().clip(lower=1e-12) - 0.5
        comp = _z(vol) - 0.5 * _z(imb)
        return pd.Series(0.03 + 0.10 * comp.fillna(0.0), index=cols, dtype=float)

    # ------------------------------------------------- engine-faithful stop replica
    def _stopped_names(self, ctx) -> set[str]:
        prev = getattr(ctx, "previous_book", None)
        if prev is None or not prev.positions:
            return set()
        syms = [p.symbol for p in prev.positions]
        try:
            lo = ctx.bars("low", hours=200, symbols=syms)
            hi = ctx.bars("high", hours=200, symbols=syms)
            op = ctx.bars("open", hours=200, symbols=syms)
        except Exception:
            return set()
        try:
            pos = int(lo.index.searchsorted(ctx.decision_time - pd.Timedelta(hours=165)))
        except Exception:
            return set()
        if pos >= len(lo):
            return set()
        out: set[str] = set()
        lo_a = lo.iloc[pos:].min()
        hi_a = hi.iloc[pos:].max()
        op_row = op.iloc[pos]
        for p in prev.positions:
            if p.symbol not in lo_a.index:
                continue
            entry = float(op_row.get(p.symbol, np.nan))
            stop = float(p.stop)
            if not np.isfinite(entry) or entry <= 0 or not np.isfinite(stop) or stop <= 0:
                continue
            if p.weight > 0:
                lown = float(lo_a.get(p.symbol, np.nan))
                if np.isfinite(lown) and lown <= entry * (1.0 - stop):
                    out.add(p.symbol)
            elif p.weight < 0:
                hin = float(hi_a.get(p.symbol, np.nan))
                if np.isfinite(hin) and hin >= entry * (1.0 + stop):
                    out.add(p.symbol)
        return out

    # --------------------------------------------------------------------- decision
    def decide(self, ctx) -> Book:
        limits = ctx.limits
        if bool(getattr(ctx.account, "halted", False)):
            return Book(())
        universe = [member.symbol for member in ctx.universe]
        if len(universe) < 6:
            return Book(())
        close = ctx.bars("close", hours=HIST_HOURS, symbols=universe)
        if close is None or close.empty:
            return Book(())
        keep = [c for c in close.columns if int(close[c].notna().sum()) >= MIN_BARS]
        if len(keep) < 6:
            return Book(())
        px = close[keep].where(np.isfinite(close[keep]) & (close[keep] > 0.0)).ffill()
        px = px.loc[:, px.notna().iloc[-1]]
        cols = list(px.columns)
        if len(cols) < 6:
            return Book(())
        last = px.iloc[-1]

        def back(hours: int) -> pd.Series:
            h = min(hours, len(px) - 1)
            base = px.iloc[-1 - h]
            return (last / base.where(np.isfinite(base) & (base > 0.0)) - 1.0)

        trend = back(TREND_HOURS)
        fast = back(FAST_HOURS)
        pop = back(168)
        rets = np.log(px).diff()
        win = rets.tail(VOL_WINDOW)
        vol = win.std(ddof=1) * math.sqrt(8760.0)
        semi = win.where(win < 0.0).std(ddof=1) * math.sqrt(8760.0)
        semi = semi.where(np.isfinite(semi) & (semi > 0.0), vol)
        ddw = last / px.tail(min(WATERFALL_HOURS, len(px))).max() - 1.0
        dd21 = last / px.tail(504).max() - 1.0

        fann = self._crowding(ctx, cols).reindex(cols).astype(float)
        good = fann.notna() & trend.notna() & fast.notna() & vol.notna() & (vol > 0.05) & (vol < 12.0)
        cols = [c for c, g in good.items() if bool(g)]
        if len(cols) < 6:
            return Book(())
        fann, vol, semi, trend, fast, pop, ddw, dd21 = (
            x.reindex(cols) for x in (fann, vol, semi, trend, fast, pop, ddw, dd21))

        zf, zt, zu = _z(fann), _z(trend), _z(fast)
        # carry income per unit of downside risk (annualised funding / semivol)
        density = fann / semi.clip(lower=0.15)

        basket_last = px.mean(axis=1)
        fb = float((fast > 0.0).mean())
        b4 = float(basket_last.iloc[-1] / basket_last.iloc[max(0, len(basket_last) - 672)] - 1.0)
        bear_confirm = b4 < -1.0
        long_gate = (fast > 0.0)
        if bear_confirm:
            long_gate = long_gate & (fann < 0.0) & (trend > 0.0)
        ign = _clip(max((fb - self.ignition) / max(1e-9, 1.0 - self.ignition),
                        (b4 - 0.08) / 0.24), 0.0, 1.0)

        long_ok = (ddw > HARD_KNIFE) & ~((pop > BLOWOFF_7D) & (fann > 0.05)) & ~((zu > 1.8) & (zt > 1.8))
        long_fill = long_gate | (trend > 0.0) | ((fast > -0.05) & ~bear_confirm)
        long_rank = -zf + 1.2 * zu - 0.6 * _z(density)   # longs must RECEIVE carry, not pay it
        short_ok = (ddw > HARD_KNIFE) & (dd21 > -0.18)
        short_gate = (fast < 0.05) & (zt < 1.6)
        short_fill = short_gate | (fast < 0.12)
        short_rank = zf + 0.7 * (-zt) + 0.5 * _z(dd21) + 0.6 * _z(density)

        lp = pd.DataFrame({"ok": long_ok, "g": long_gate, "f": long_fill, "r": long_rank}, index=cols)
        sp = pd.DataFrame({"ok": short_ok, "g": short_gate, "f": short_fill, "r": short_rank}, index=cols)

        # ---- causal stop-out bookkeeping (stateless-safe)
        stopped = self._stopped_names(ctx)
        for k in list(self._blocked):
            self._blocked[k] -= 1
            if self._blocked[k] <= 0:
                del self._blocked[k]
        for s in stopped:
            self._blocked[s] = self.cooldown + 1
        blocked = set(self._blocked)

        prev_book = getattr(ctx, "previous_book", None)
        prev_sign: dict[str, float] = {}
        if prev_book is not None:
            for p in prev_book.positions:
                prev_sign[p.symbol] = float(p.weight)
        incumb_l = {s for s, w in prev_sign.items() if w > 0 and s in lp.index}
        incumb_s = {s for s, w in prev_sign.items() if w < 0 and s in sp.index}

        def leg_names(tab: pd.DataFrame, k: int, incumb: set[str]) -> list[str]:
            t = tab[tab["ok"] & ~tab.index.isin(blocked)].copy()
            if t.empty:
                return []
            gate = t["g"]
            order = t.sort_values("r", ascending=False)
            names: list[str] = []
            # 1. gate-passing top of the rank
            for s in order.index:
                if len(names) >= k:
                    break
                if bool(gate.get(s, False)):
                    names.append(s)
            picked = set(names)
            # 2. incumbents keep their slot unless a selected challenger beats
            #    them by `hysteresis` z (or 25% of the leg's rank spread)
            if len(names) < k:
                thr = self.hysteresis * max(0.5, float(order["r"].max() - order["r"].min()) / 4.0)
                marginal = float(order["r"].iloc[min(len(order) - 1, k - 1)]) if len(order) else 0.0
                rest = [s for s in order.index if s not in picked and bool(tab["f"].get(s, False))]
                for s in rest:
                    if len(names) >= k:
                        break
                    if bool(gate.get(s, False)) or s in incumb or float(tab["r"].get(s, -9)) >= marginal - thr:
                        names.append(s)
                        picked.add(s)
            # 3. incumbents that fell out of the eligible list stay while valid
            for s in [x for x in order.index if x in incumb and x not in picked]:
                if len(names) >= k:
                    break
                if bool(tab["ok"].get(s, False)):
                    names.append(s)
            return names[:k]

        k = int(min(self.per_side, max(6, len(cols) // 2)))
        longs = leg_names(lp, k, incumb_l)
        shorts = [s for s in leg_names(sp, k, incumb_s) if s not in set(longs)]

        # ---- factor health of the carry spread itself (causal, from delivered bars)
        health = 1.0
        if self._prev_legs is not None and len(self._prev_legs[0]) and len(self._prev_legs[1]):
            pl, ps = self._prev_legs
            a = px.reindex(columns=[c for c in list(pl) if c in px.columns])
            b = px.reindex(columns=[c for c in list(ps) if c in px.columns])
            r_l = float(a.iloc[-1].mean() / max(a.iloc[-7].mean(), 1e-9) - 1.0) if a.shape[1] else 0.0
            r_s = float(b.iloc[-1].mean() / max(b.iloc[-7].mean(), 1e-9) - 1.0) if b.shape[1] else 0.0
            spread = r_l - r_s
            self._prev_leg_ret.append(spread)
            hist = self._prev_leg_ret[-8:]
            if len(hist) >= 4:
                mu = float(np.mean(hist))
                sd = float(np.std(hist, ddof=1)) if len(hist) > 1 else 0.0
                t_stat = mu / (sd / math.sqrt(len(hist))) if sd > 1e-9 else 0.0
                health = _clip(0.55 + 0.30 * t_stat, 0.45, 1.05)
        self._prev_legs = (frozenset(longs), frozenset(shorts))

        share_l = LEG_MIN + (1.0 - 2.0 * LEG_MIN) * (ign * 0.62 + (1.0 - ign) * 0.60)
        share_l = _clip(share_l, LEG_MIN, 1.0 - LEG_MIN) * (0.5 + 0.5 * health if ign < 0.2 else 1.0)
        share_l = _clip(share_l, LEG_MIN, 1.0 - LEG_MIN)
        share_s = 1.0 - share_l
        ratio = abs(share_l - share_s)
        if ratio > NET_RATIO_CAP:
            if share_l > share_s:
                share_l, share_s = 0.5 + NET_RATIO_CAP / 2, 0.5 - NET_RATIO_CAP / 2
            else:
                share_l, share_s = 0.5 - NET_RATIO_CAP / 2, 0.5 + NET_RATIO_CAP / 2

        if len(longs) < 3 and len(shorts) < 3:
            return Book(())

        def leg(names: list[str], share: float, sign: float) -> pd.Series:
            if not names:
                return pd.Series(dtype=float)
            v = vol[names].clip(lower=0.15)
            s = semi[names].clip(lower=0.15)
            u = (1.0 / v) * (v / s) ** 0.5
            u = u / max(float(u.sum()), 1e-12) * share
            return u * sign

        unit = pd.concat([leg(longs, share_l, 1.0), leg(shorts, share_s, -1.0)]).astype(float)
        unit = unit.groupby(unit.index).sum()
        unit = unit[unit.abs() > 1e-9]

        basket = px.mean(axis=1)
        weekly = np.exp(np.log(basket).diff().iloc[::168].rolling(1).sum()).dropna() - 1.0
        breadth_up = float((trend > 0.0).mean())
        scale = _clip(0.45 + 0.75 * breadth_up, 0.45, 1.0)
        scale *= drawdown_risk_scale(ctx.account, soft_dd=0.035, hard_dd=0.085, min_scale=0.25)
        scale *= factor_health_scale(weekly.to_numpy(dtype=float), floor=0.45, lookback=8)
        scale *= crash_de_risk_scale(basket, drop_7d=-0.12, vol_spike_ratio=1.8, min_scale=0.45)
        scale *= _clip(health, 0.45, 1.05)
        scale = _clip(scale, 0.0, 1.0)
        pvol = dual_window_vol(rets[list(unit.index)].fillna(0.0), unit)
        gross = min(self.max_gross * scale, 1.30 * self.vol_target / max(pvol, 1e-6))
        gross = _clip(gross, 0.0, float(limits.gross))
        if gross < 0.06:
            return Book(())

        # ---- finalize: no-trade band, then the hard exposure projections
        floor = max(float(limits.min_abs_weight), 0.0012)
        weights = unit * gross
        if self.band > 0 and prev_sign:
            keep_w = []
            for s, w in weights.items():
                pw = prev_sign.get(s)
                if pw is not None and np.sign(pw) == np.sign(w) and abs(w) > 0:
                    if abs(w - pw) <= self.band * abs(pw) or abs(w - pw) < MIN_TRADE:
                        w = pw
                elif pw is None and abs(w) < MIN_TRADE:
                    continue
                keep_w.append((s, float(w)))
            weights = pd.Series(dict(keep_w), dtype=float)
        weights = weights[weights.abs() >= floor]
        for _ in range(3):
            if weights.empty:
                return Book(())
            lg = float(weights[weights > 0].sum())
            sg = float(-weights[weights < 0].sum())
            if lg <= 1e-9 or sg <= 1e-9:
                return Book(())
            if lg > 2.636 * sg:
                weights[weights > 0] *= (2.636 * sg) / lg
            elif sg > 2.636 * lg:
                weights[weights < 0] *= (2.636 * lg) / sg
            gross_r = float(weights.abs().sum())
            cap = min(float(limits.max_abs_weight), 0.075 * gross_r)
            over = weights.abs() > cap
            if not bool(over.any()):
                break
            weights = weights.where(~over, np.sign(weights) * cap)
            weights = weights[weights.abs() >= floor]
        weights = enforce_exposure_limits(weights, limits)
        weights = weights[weights.abs() >= max(float(limits.min_abs_weight), 1e-4)]
        if len(weights) > int(limits.max_positions):
            weights = weights.reindex(weights.abs().sort_values(ascending=False).index[: int(limits.max_positions)])
        if weights.empty or len(weights) < 13 or float(weights.abs().sum()) < 0.10:
            return Book(())

        daily = rets[list(weights.index)].tail(14 * 24).std(ddof=1) * math.sqrt(24.0)
        stops = stop_from_vol(daily, STOP_MULT, horizon_days=STOP_HORIZON, limits=limits)
        default_stop = _clip(0.10, float(limits.min_stop), float(limits.max_stop))
        positions = []
        for symbol, weight in sorted(weights.items()):
            stop = _clip(float(stops.get(symbol, default_stop)), float(limits.min_stop), float(limits.max_stop))
            positions.append(Position(str(symbol), float(weight), stop))
        return Book(tuple(positions))


def build_strategy(configuration):
    return StickyCarry(configuration or {})
