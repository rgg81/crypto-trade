"""Lottery coins — round 3.

People overpay for a coin whose recent path was made of a few violent up-days, and neglect the
ones that grind along quietly. The measure is built on each coin's OWN (universe-demeaned) daily
returns and expressed in units of the coin's own volatility, so it is a rate and not a dollar:

    lottery = z(top-3 daily gains / own vol) + z(skew of own daily returns) + 0.5 * z(log own vol)

and we go against it: long the quiet tail, short the jackpot tail.

What changed this round, each step measured in the engine:

  * RATES, not dollars. Round 2 ranked on z(t3)+z(sd) in return units, which is a bet on small
    coins, and needed an inverse-vol sizing layer that quietly re-imported the trend book. Measured
    in volatility units the same ranking needs no such layer and loads ~0.4 (not 1.4) on the shared
    trend book.
  * the score is de-trended at the name level (residual on the coin's 21d move in vol units), so
    the book cannot express a momentum view at all.
  * decisions every 4th week, and in between the held names keep the weights they were given: the
    fade is slow, and paying 15 bp a side to re-pick it every week was round 2's entire loss.
  * inverse-volatility inside each leg, book scaled to the volatility target, widest legal stops.
"""
import numpy as np
import pandas as pd
from t62sdk import Book, Position, dual_window_vol, enforce_exposure_limits

FORM = "m3skv"        # the measure; deliberately not a configuration number
HOLD = 4              # weeks between re-selections
STRATA = 0            # 0 = de-trended ranking; >=2 = rank inside k recent-return strata
VOL_POW = 0.0         # 0 = equal weight inside a leg: inverse-vol weighting re-imports the
                      # volatility/trend bet it is supposed to avoid (measured: uSh 0.20 -> 0.24)
CAP = 0.06            # one name's share of the unit book
BAND = 0.0            # rank hysteresis (0 = off: tested, it does not help)


def _z(x):
    x = pd.Series(x).astype(float)
    s = float(x.std())
    if not np.isfinite(s) or s <= 0:
        return x * 0.0
    return ((x - x.mean()) / s).clip(-3.0, 3.0)


def _risk_scale(dd, lo=0.45, hi=0.05, hard=0.11):
    """1.0 near the peak, down to `lo` at `hard` drawdown (the account dies at 15%)."""
    if dd <= hi:
        return 1.0
    if dd >= hard:
        return lo
    return 1.0 - (dd - hi) / max(hard - hi, 1e-9) * (1.0 - lo)


def build_strategy(configuration):
    cfg = configuration
    W = int(cfg.get("window_days", 90))
    per = int(cfg.get("per_side", 10))
    target = float(cfg.get("forecast_volatility", 0.045))
    stopf = float(cfg.get("stop_fraction", 0.18))
    TD = int(cfg.get("trend_days", 21))
    hold = max(1, int(cfg.get("hold_weeks", HOLD)))
    strata = int(cfg.get("strata", STRATA))
    form = str(cfg.get("form", FORM))

    class Strategy:
        def __init__(self):
            self.week = -1
            self.weights = None
            self.chosen = None

        # ---------- per-coin statistics over the visible history ----------
        def stats(self, close):
            daily = close.iloc[close.index.hour == 23]                 # price at each midnight
            ret = np.log(daily.where(daily > 0)).diff()
            r = ret.iloc[-W:]
            r = r.loc[:, r.notna().mean() >= 0.85]
            if r.shape[1] < 8:
                return None
            a = r.sub(r.mean(axis=1), axis=0).to_numpy(float)          # the coin's own part
            hi = np.sort(np.where(np.isfinite(a), a, -np.inf), axis=0)
            lo = np.sort(np.where(np.isfinite(a), a, np.inf), axis=0)
            m = np.nanmean(a, axis=0)
            c2 = np.nanmean((a - m) ** 2, axis=0)
            c3 = np.nanmean((a - m) ** 3, axis=0)
            sd = np.sqrt(np.maximum(c2, 1e-12))
            up = np.nansum(np.clip(a, 0, None), axis=0)
            dn = np.nansum(np.clip(a, None, 0), axis=0)
            rt = a[-TD:]
            trend = np.nansum(rt - np.nanmean(rt, axis=1, keepdims=True), axis=0)
            f = pd.DataFrame({
                "t1": hi[-1], "t3": hi[-3:].mean(0), "b1": lo[0], "sd": sd,
                "skew": c3 / np.power(np.maximum(c2, 1e-12), 1.5),
                "path": up + dn, "trend": trend,
            }, index=r.columns)
            f = f[np.isfinite(f["t3"]) & np.isfinite(f["trend"]) & (f["sd"] > 1e-5)]
            return f if len(f) >= 8 else None

        # ---------- the lottery score ----------
        def score(self, f):
            sd = np.maximum(f["sd"], 1e-5)
            forms = {
                "t3sd": _z(f["t3"]) + _z(sd),                       # round-2 measure (dollars)
                "m3": _z(f["t3"] / sd),                             # the jackpot days, in sigmas
                "m3sk": _z(f["t3"] / sd) + _z(f["skew"]),
                "m3skv": _z(f["t3"] / sd) + _z(f["skew"]) + 0.5 * _z(np.log(sd)),
                "m3v": _z(f["t3"] / sd) + 0.5 * _z(np.log(sd)),
                "m1": _z(f["t1"] / sd),
                "sh3": _z(f["t3"] / np.maximum(f["path"], 1e-9)),   # path made of a few days
                "skew": _z(f["skew"]),
                "iv": _z(np.log(sd)),                               # the wild-swing part alone
            }
            return forms[form]

        # ---------- the two tails ----------
        def pick(self, f):
            s = self.score(f)
            n = len(f)                       # a thin hidden universe still gets a book
            k = per if n >= 2 * per + 2 else max(3, n // 2 - 1)
            tr = _z(f["trend"] / np.maximum(f["sd"], 1e-4))          # recent move in sigmas
            if strata >= 2:
                lab = pd.Series(pd.qcut(tr.rank(method="first"), strata, labels=False),
                                index=f.index)
                k = max(1, int(np.ceil(k / strata)))
                longs, shorts = [], []
                for _, grp in s.groupby(lab.values):
                    o = grp.sort_values()
                    if len(o) < 2 * k:
                        continue
                    longs += list(o.index[:k])
                    shorts += list(o.index[-k:])
                return longs, shorts, s
            y = _z(s)
            b = float(np.cov(y.to_numpy(float), tr.to_numpy(float))[0, 1] /
                      max(float(np.var(tr)), 1e-12))
            sc = _z(y - b * tr).dropna().sort_values()               # cannot hold a trend view
            return list(sc.index[:k]), list(sc.index[-k:]), sc

        def hysterese(self, sc, longs, shorts):
            if BAND <= 0 or self.chosen is None:
                return longs, shorts
            order = list(sc.index)
            n = max(len(order), 1)
            pos = {nm: i for i, nm in enumerate(order)}
            edge = max(per, int(BAND * n))
            old_l, old_s = self.chosen
            k = per
            keep_l = [nm for nm in old_l if pos.get(nm, n) <= edge]
            keep_s = [nm for nm in old_s if pos.get(nm, -1) >= n - 1 - edge]
            return ((keep_l + [x for x in longs if x not in keep_l])[:k],
                    (keep_s + [x for x in shorts if x not in keep_s])[:k])

        def size(self, f, longs, shorts):
            v = f["sd"].clip(lower=0.004)

            def leg(names):
                g = 1.0 / v[names] ** VOL_POW
                tot = float(g.sum())
                return (g / tot * 0.5).clip(upper=CAP) if tot > 0 else pd.Series(dtype=float)
            return pd.concat([leg(longs), -leg(shorts)])

        # ---------- weekly ----------
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            close = ctx.bars("close", hours=min(24 * (W + TD + 6), 17520))
            f = self.stats(close)
            if f is None:
                return Book(())
            self.week += 1
            if self.weights is None or self.week % hold == 0:
                longs, shorts, sc = self.pick(f)
                longs, shorts = self.hysterese(sc, longs, shorts)
                if len(longs) + len(shorts) < 6:
                    return Book(())
                self.chosen = (longs, shorts)
                unit = self.size(f, longs, shorts)
                if unit.empty:
                    return Book(())
                hourly = np.log(close.where(close > 0)).diff()
                fc = dual_window_vol(hourly, unit)
                if not np.isfinite(fc) or fc <= 1e-6:
                    return Book(())
                eq = float(getattr(ctx.account, "equity", 0.0) or 0.0)
                hw = float(getattr(ctx.account, "high_water", 0.0) or 0.0)
                dd = max(0.0, 1.0 - eq / hw) if hw > 0 else max(
                    0.0, float(getattr(ctx.account, "maximum_drawdown", 0.0) or 0.0))
                self.weights = unit * min(1.0, target / fc) * _risk_scale(dd)
            w = self.weights
            w = w[w.index.isin({m.symbol for m in ctx.universe})]    # never name a dead coin
            if w.empty:
                return Book(())
            w = enforce_exposure_limits(w, ctx.limits)
            if w.empty:
                return Book(())
            stop = float(np.clip(stopf, ctx.limits.min_stop, ctx.limits.max_stop))
            return Book(tuple(Position(str(k), float(v), stop) for k, v in w.items()
                              if abs(float(v)) > 1e-9))

    return Strategy()
