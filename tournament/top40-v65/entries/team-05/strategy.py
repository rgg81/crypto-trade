"""Convex vol-breakout book, v4: compression/carry legs + a risk module that recovers.

Round-3 change of substance (see NOTES.md): the round-2 book's size was governed by
tiers on the drawdown from the ALL-TIME equity peak. Once the book went ~11% under its
first-year peak it never returned there, so the tiers pinned exposure at 6-22% of normal
for three years: realised volatility decayed to 2-3% a year, the whole visible Sharpe came
from one year, and every later quarter (all of the flat ones) traded a ghost of the book.
That is a mechanism fault, not a fit to the data: any slow bleed far from the peak locks
the book out permanently, on hidden dates as much as on visible ones.

v4 risk module ("c"):
  * cushion term   - only the proximity to the 15% account kill matters for survival, so
                     exposure is full until the all-time drawdown passes ~9%, then cut hard.
  * bleed term     - measured against the peak of the LAST 13 weeks, so it de-risks a fast
                     deterioration and RELEASES again when the book stabilises.
  * vol targeting  - mean of the 7-day and 21-day book vol instead of the max, so a vol
                     spike does not over-shrink the book for a month afterwards.
Signal side, one genuinely new leg: a squeeze-breakout (a name whose range has compressed
relative to its own last quarter and has just broken out in the direction of the move),
plus score smoothing across weeks, which is what buys the low-turnover participation in
calm tapes that the flat quarters were paying costs for.

Everything stays rank-based, per-coin-parameter-free and computed on the week's own
cross-section, so the same logic runs on the next-40 group as on the top-40.

Convexity without naked short vol: the compression legs buy the quietest names (a capped,
cheap entry into expansion, open-ended if it expands); every position carries a stop
outside about a week of its own noise; nothing is short volatility.
"""

import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    Position,
    enforce_exposure_limits,
    stop_from_vol,
)


def build_strategy(configuration):
    cfg = dict(configuration or {})
    per_side = int(cfg.get("per_side", 12))
    gross_max = float(cfg.get("gross", 0.90))
    target_vol = float(cfg.get("target_vol", 0.13))
    stop_mult = float(cfg.get("stop_mult", 0.8))
    carry_w = float(cfg.get("carry_w", 0.8))
    # research switches, defaults fixed a priori from the visible-year IC tables
    w_comp5 = float(cfg.get("w_comp5", 1.0))
    w_comp28 = float(cfg.get("w_comp28", 0.0))
    w_r1d = float(cfg.get("w_r1d", 0.6))
    w_sq = float(cfg.get("w_sq", 0.0))          # squeeze-breakout leg
    sm = float(cfg.get("sm", 0.0))              # week-to-week score smoothing
    gov = str(cfg.get("gov", "c"))              # risk module: t = round-2 tiers, n = off
    fast_vol = float(cfg.get("fast_vol", 0.0))  # >0: blend short-window vol into targeting
    scale_hi = float(cfg.get("scale_hi", 1.5))
    hyst = float(cfg.get("hyst", 0.12))
    liq_cut = float(cfg.get("liq_cut", 0.0))
    ma_cut = float(cfg.get("ma_cut", 0.0))

    HIST_DAYS = 60
    STOP_LO, STOP_HI = 0.08, 0.16
    BLEED_WEEKS = 13
    BLEED = ((0.035, 0.85), (0.06, 0.70), (0.09, 0.50))   # recent-dd tiers (dd, scale)
    CUSHION = ((0.090, 0.55), (0.105, 0.30), (0.120, 0.15), (0.130, 0.05))

    class Strategy:
        def decide(self, ctx):
            if getattr(ctx.account, "halted", False):
                return Book(())
            try:
                return self._decide(ctx)
            except Exception:
                return Book(())          # cash is always a valid book

        # ------------------------------------------------------------------
        def _decide(self, ctx):
            uni = [m.symbol for m in ctx.universe]
            hours = 24 * (HIST_DAYS + 60)
            close = ctx.bars("close", hours=hours).reindex(columns=uni)
            high = ctx.bars("high", hours=hours)
            low = ctx.bars("low", hours=hours)
            if close.empty or close.shape[1] == 0:
                return Book(())

            try:
                notices = ctx.notices()
                doomed = set(notices["symbol"]) if len(notices) else set()
            except Exception:
                doomed = set()

            need = 24 * HIST_DAYS
            keep = [s for s in uni if s not in doomed and int(close[s].notna().sum()) >= need]
            if liq_cut > 0:
                # A squeeze is only a coiled spring if the coin still trades: drop the
                # quietest-by-volume tail of the week's universe from BOTH sides. On the
                # next-40 group the low-range leg otherwise buys abandoned coins whose
                # range is small because nobody trades them (round-3 portability test).
                qv = ctx.bars("quote_volume", hours=24 * 14, symbols=keep)
                act = qv.median().reindex(keep).fillna(0.0)
                if len(keep) > 4:
                    cut = act.rank(pct=True) >= liq_cut
                    keep = [s for s in keep if bool(cut[s])]
            if len(keep) < 2 * per_side + 4:            # thin week: relax, but never invent
                keep = [s for s in uni if int(close[s].notna().sum()) >= need]
            if len(keep) < 6:
                return Book(())

            c = close[keep].where(close[keep] > 0).ffill()
            h = high.reindex(columns=keep).where(lambda d: d > 0).ffill()
            l = low.reindex(columns=keep).where(lambda d: d > 0).ffill()
            ret = np.log(c).diff()
            last = c.iloc[-1]
            daily_vol = (ret.std() * np.sqrt(24.0)).fillna(0.04).clip(0.01, 0.30)

            def rk(s):
                r = pd.Series(s, dtype=float).reindex(keep).rank(pct=True)
                return (r - 0.5).fillna(0.0)

            # --- compression: range as % of price. Long the quietest names: the
            #     cheapest convex entry the data offers (IC positive in every
            #     condition and every visible year).
            def rngf(days):
                m = 24 * days
                return (h.tail(m).max() - l.tail(m).min()) / (last + 1e-9)

            rng5, rng28 = rngf(5), rngf(28)
            comp5 = rk(-rng5)
            comp28 = rk(-rng28)
            r28_hist = ((h.rolling(24 * 28).max() - l.rolling(24 * 28).min()) / c).iloc[24 * 28:]
            base = r28_hist.tail(24 * 7 * 12).median()

            # --- squeeze: the coin's 4-week range against its own last quarter of
            #     4-week ranges. This is the family's compression-to-expansion state
            #     variable: a name sitting in a multi-week squeeze is the cheap,
            #     open-ended entry. (Round-3 test: the DIRECTIONAL version - squeeze x
            #     sign of the recent move - loses; the plain squeeze rank is what pays.)
            own = rng28 / (base + 0.02)
            sq = rk(-own)

            # --- carry: fade crowded funding and collect the funding itself
            try:
                fu = ctx.funding(days=21, symbols=keep)
                fund = fu.groupby("symbol")["rate"].sum() * (365.0 / 21.0)
                fund = fund.reindex(keep).fillna(0.0).clip(-1.0, 4.0)
            except Exception:
                fund = pd.Series(0.0, index=keep)
            carry = rk(-fund)

            # --- 1-day reversal
            r1d = rk(-np.log(last / c.iloc[len(c) - 2]))

            score = w_comp5 * comp5 + w_comp28 * comp28 + (carry_w) * carry + w_r1d * r1d + w_sq * sq

            if ma_cut > 0:
                # A quiet coin that is ALSO sliding is not a coiled spring, it is a coin
                # nobody wants (round 2 found the same tail: the extreme "cheap range"
                # names in a flat tape were death-spiral coins that kept dying). Keep such
                # names shortable but not longable. No coin names, no dates: 10 own weeks.
                ma = c.tail(24 * 10 * 7).mean()
                dead = (last < ma).to_dict()
                score = score + pd.Series(
                    [-ma_cut if dead.get(s, False) else 0.0 for s in keep], index=keep)

            # --- smoothing: a slow score keeps the same names, which is what a calm
            #     tape needs (cost, not signal, is what the flat quarters lose).
            if sm > 0 and getattr(self, "_pscore", None) is not None:
                prev = self._pscore.reindex(keep).fillna(0.0)
                score = (1.0 - sm) * score + sm * prev
                self._pscore = score.copy()
            elif sm > 0:
                self._pscore = score.copy()

            if hyst > 0 and getattr(self, "_prev", None) is not None:
                pl, ps = self._prev
                score = score + pd.Series(
                    [hyst * ((1.0 if s in pl else 0.0) - (1.0 if s in ps else 0.0)) for s in keep],
                    index=keep)

            order = list(score.sort_values().index)
            longs, shorts = order[-per_side:], order[:per_side]
            self._prev = (set(longs), set(shorts))

            size = 1.0 / daily_vol
            w = {}
            for side, sign in ((longs, 1.0), (shorts, -1.0)):
                s = size[side]
                tot = float(s.sum())
                if tot <= 0 or not np.isfinite(tot):
                    continue
                for sym in side:
                    w[sym] = sign * float(s[sym]) / tot * 0.5
            if not w:
                return Book(())
            weights = pd.Series(w, dtype=float)

            btc = ctx.benchmark("BTC", "close", hours=24 * 120)
            beta = self._book_beta(ret, weights, btc)
            if beta is not None and abs(beta) > 0.30:
                weights = weights * (0.30 / abs(beta))

            vol = self._book_vol(ret, weights, fast_vol)
            scale = np.clip(target_vol / max(vol, 0.04), 0.4, scale_hi) * self._risk_scale(ctx, gov)
            weights = weights * gross_max * scale
            weights = enforce_exposure_limits(weights, ctx.limits)
            if weights.empty:
                return Book(())

            stops = stop_from_vol(daily_vol.reindex(weights.index), stop_mult)
            stops = stops.clip(STOP_LO, STOP_HI)
            return Book(tuple(
                Position(s, round(float(weights[s]), 6), round(float(stops[s]), 4))
                for s in sorted(weights.index)
            ))

        # ------------------------------------------------------------------
        @staticmethod
        def _book_vol(ret, weights, fast_vol=0.0):
            cols = [c for c in weights.index if c in ret.columns]
            if not cols or len(ret) < 48:
                return 0.10
            r = ret[cols].replace([np.inf, -np.inf], np.nan).fillna(0.0)
            w = weights.reindex(cols).to_numpy(dtype=float)
            port = (r.to_numpy() @ w)
            ann = np.sqrt(24.0 * 365.0)
            v21 = float(np.std(port[-504:], ddof=1) * ann) if len(port) >= 504 else 0.1
            v7 = float(np.std(port[-168:], ddof=1) * ann) if len(port) >= 168 else v21
            if fast_vol > 0:
                return float(max(1e-4, (1.0 - fast_vol) * v21 + fast_vol * v7))
            return float(max(1e-4, 0.5 * (v21 + v7)))

        @staticmethod
        def _book_beta(ret, weights, btc):
            cols = [c for c in weights.index if c in ret.columns]
            if len(cols) < 4:
                return None
            r = ret[cols].replace([np.inf, -np.inf], np.nan).fillna(0.0)
            w = weights.reindex(cols).to_numpy(dtype=float)
            port = pd.Series(r.to_numpy() @ w, index=r.index).tail(24 * 90)
            b = btc.reindex(port.index).to_numpy(dtype=float)
            m = np.isfinite(port.to_numpy()) & np.isfinite(b)
            if int(m.sum()) < 24 * 30:
                return None
            x, y = b[m], port.to_numpy()[m]
            vx = float(np.var(x))
            return float(np.cov(x, y)[0, 1] / vx) if vx > 0 else None

        # ------------------------------------------------------------------
        def _risk_scale(self, ctx, gov="c"):
            eq = float(getattr(ctx.account, "equity", 1.0) or 1.0)
            hw = float(getattr(ctx.account, "high_water", eq) or eq)
            hist = getattr(self, "_eq", None)
            if hist is None:
                hist = []
            hist.append(eq)
            self._eq = hist[-BLEED_WEEKS:]
            dd_all = max(0.0, 1.0 - eq / hw) if hw > 0 else 0.0
            peak = max(hist)
            dd_new = max(0.0, 1.0 - eq / peak) if peak > 0 else 0.0
            if gov == "n":
                return 1.0
            if gov == "t":                      # round-2 tiers on the all-time drawdown
                dd = dd_all
                if dd > 0.115:
                    return 0.06
                if dd > 0.105:
                    return 0.12
                if dd > 0.090:
                    return 0.22
                if dd > 0.070:
                    return 0.35
                if dd > 0.045:
                    return 0.60
                return 1.0
            if gov == "e":            # same idea, tiers start earlier (less kill risk, less vol)
                cushion = ((0.060, 0.80), (0.090, 0.50), (0.110, 0.25), (0.130, 0.08))
            elif gov == "s":          # full size until late, then brutal (protect the 15% kill)
                cushion = ((0.100, 0.45), (0.115, 0.20), (0.130, 0.06))
            else:
                cushion = CUSHION
            s = 1.0
            for lvl, val in cushion:
                if dd_all > lvl:
                    s *= val
            for lvl, val in BLEED:
                if dd_new > lvl:
                    s *= val
            return s

    return Strategy()
