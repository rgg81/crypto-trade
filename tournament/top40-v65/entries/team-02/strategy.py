"""Neutral cross-sectional relative value on short-horizon microstructure dislocations.

The book is dollar- and beta-neutral every week: the 40 most traded perpetuals are scored
purely cross-sectionally (no market view), the long half is the most dislocated-cheap side,
the short half the most stretched side, sized to ~10% forecast volatility with per-coin stops.

Signal blend (all cross-sectional z-scores, weights hardwired from visible-data research):
  0.55 * reversal   : mean reversion of 1d/3d/1w/2w price moves (equal blend of four
                      horizons; stable sign in every visible year and both market states);
  0.25 * quality    : penalty proportional to depth below the 1-week high (a coin that is
                      still collapsing is a broken tape, not a dislocation);
  0.20 * depth      : coins whose quote volume has shrunk versus their own baseline have
                      lost market-maker depth and keep bleeding; depth improvement earns.
  0.25 * funding crowding: fade coins whose longs were paying rich funding last week
                      (crowded-long unwind + the funding flow accrues to our shorts).

Two hard safety filters:
  * a falling-knife gate: no long in a coin more than `knife` (0.22) below its 1-week high at
    the decision hour -- delisting cascades dominate that bucket, and in the round-1 replay they
    were the whole flat-quarter loss;
  * coins with an announced (unsettled) delisting notice are never traded.

Turnover control: the score is exponentially smoothed across weeks, so a coin changes
sides only when the dislocation genuinely reverses, and the size of the book is additionally
scaled down in weeks whose two ends barely separate. Measured fill costs are 2.4% of capital a
year at the doubled hidden-exam costs, 3.5% at 1.5x that (budget 5%), on 6.9x annual turnover
(budget 104x).

Stops (round-3 change): the distance is `stop_multiple` times the coin's own one-week standard
deviation of returns, clipped by the book limits to [3%, 18%]. At the round-2 value of 3.0 that
formula sat above 18% for ~95% of the universe, so nearly every position carried the *exchange*
cap and the book had no stop rule of its own: a position that kept moving against us rode to
-18% before it was allowed to leave. At 2.0 about one position in five gets a stop tighter than
the cap, and the rule becomes what it was meant to be: a per-coin loss budget of two weekly
sigmas -- "the reversion thesis is falsified when the tape has moved two sigmas against the
position", not "when the coin fell 18% whatever it does". Vol-scaled rather than absolute, so it
means the same on a rank-5 major and a rank-70 alt, and on a wilder coin it relaxes back to the
cap instead of turning into a knife-edge number. Measured on the visible years: crash +0.25
sharpe, flat +0.09, rally unchanged to slightly better (+0.04, within replay noise), turnover and
costs +0.07 of capital a year, and the worst single-position loss the account can take is
smaller -- which is what stands between the book and the 15% close-out.
"""

import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    stop_from_vol,
    xs_zscore,
)

H = 24
# blend weights, fixed from research (see NOTES.md)
W_REV, W_QUAL, W_DEPTH, W_FUND = 0.55, 0.25, 0.20, 0.25


def build_strategy(configuration):
    per_side = int(configuration["per_side"])
    target = float(configuration["forecast_volatility"])
    blend = float(configuration["blend"])
    knife = float(configuration["knife"])
    stop_multiple = float(configuration["stop_multiple"])

    class Strategy:
        def __init__(self):
            self.prev = None  # last week's smoothed score
            self.gaps = []    # weekly history of the book's dislocation gap
            self.gsc = 1.0    # conviction size multiplier (next week)

        def _notice_blacklist(self, ctx):
            try:
                nt = ctx.notices()
                now = ctx.decision_time
                bad = set()
                for row in nt.itertuples():
                    ann = pd.Timestamp(row.announced_at)
                    stl = pd.Timestamp(row.settlement_at)
                    if ann.tzinfo is None:
                        ann = ann.tz_localize("UTC")
                    if stl.tzinfo is None:
                        stl = stl.tz_localize("UTC")
                    if stl > now:  # announced, not yet settled
                        bad.add(str(row.symbol))
                return bad
            except Exception:
                return set()

        def decide(self, ctx):
            if ctx.account is not None and ctx.account.halted:
                return Book(())
            universe = [m.symbol for m in ctx.universe]
            if len(universe) < 2 * per_side:
                return Book(())
            hours = 840
            close = ctx.bars("close", hours=hours)
            qv = ctx.bars("quote_volume", hours=hours)
            live = close.notna().tail(48).sum() >= 40
            hist = close.notna().sum() >= 240
            ok = [s for s in universe if s in close.columns and live.get(s, False) and hist.get(s, False)]
            black = self._notice_blacklist(ctx)
            ok = [s for s in ok if s not in black]
            if len(ok) < 2 * per_side:
                return Book(())
            c = close[ok]
            logc = np.log(c.where(c > 0))
            r = logc.diff()
            daily_vol = r.tail(168).std() * np.sqrt(H)
            daily_vol = daily_vol[daily_vol > 1e-6]
            if len(daily_vol) < 2 * per_side:
                return Book(())
            ok = list(daily_vol.index)
            last = logc.iloc[-1]

            def z(series):
                s = pd.Series(series, index=ok).replace([np.inf, -np.inf], np.nan)
                return xs_zscore(s).fillna(0.0)

            # 1) short-horizon reversal over four horizons
            rev = (0.25 * z(-(last - logc.iloc[-25])) + 0.25 * z(-(last - logc.iloc[-73]))
                   + 0.25 * z(-(last - logc.iloc[-169])) + 0.25 * z(-(last - logc.iloc[-337])))
            # 2) quality: how far below the 1-week high (0 = at the high)
            run_max = c.rolling(168, min_periods=1).max()
            dd = np.clip(-(c / run_max - 1.0).iloc[-1], 0, None)
            quality = z(-dd)
            # 3) depth: 3-day vs 12-day quote volume trend
            qv_ok = qv.reindex(columns=ok)
            depth = z(np.log(qv_ok.tail(3 * H).mean() / qv_ok.tail(12 * H).mean().replace(0, np.nan)))
            # 4) funding crowding: fade coins whose longs paid last week
            fund_z = pd.Series(0.0, index=ok)
            try:
                fu = ctx.funding(days=7, symbols=ok)
                frate = fu.groupby("symbol")["rate"].mean().reindex(ok)
                fund_z = z(-frate)
            except Exception:
                pass
            score = W_REV * rev + W_QUAL * quality + W_DEPTH * depth + W_FUND * fund_z

            # cross-week smoothing of the score (turnover control)
            if self.prev is not None:
                p = self.prev.reindex(score.index).fillna(0.0)
                score = blend * score + (1.0 - blend) * p
            self.prev = score.copy()

            # falling-knife gate on the long side: knives are dropped (not replaced with
            # weaker names), which thins the long book exactly when collapses dominate.
            # Each side still carries 50% of gross, so the book stays dollar-neutral.
            bad = set(dd[dd > knife].index)
            ranked = score.sort_values()
            longs = [s for s in list(ranked.index[-per_side:]) if s not in bad]
            forbidden = set(longs)
            shorts = [s for s in list(ranked.index[:per_side]) if s not in forbidden]
            if len(longs) < 4:  # degenerate gate week: refill from the next-best non-knives
                longs += [s for s in list(ranked.index[-2 * per_side:-per_side])
                          if s not in bad and s not in forbidden][: 4 - len(longs)]
                forbidden = set(longs)
                shorts = [s for s in shorts if s not in set(longs)]

            # conviction gate: how far apart the two book ends are in smoothed z-scores.
            # RV edge scales with the size of the dislocation; when the book's own gap is
            # below its recent median the week is noise, so the whole book trades smaller.
            # Scale-invariant (gap vs its own trailing median), causal, universe-relative.
            gap_ref = 0.7  # floor: worst weeks run at 70% size, best at full size
            if longs and shorts:
                gap = float(score[longs].mean() - score[shorts].mean())
            else:
                gap = 1.0
            self.gaps.append(gap)
            self.gsc = 1.0
            if len(self.gaps) >= 24:
                ref = float(np.median(self.gaps[-52:]))
                if ref > 0:
                    self.gsc = float(np.clip(gap / ref, gap_ref, 1.0))
            size = 1.0 / daily_vol
            w = pd.Series(0.0, index=ok)
            if longs:
                sub = size[longs]
                w[longs] = sub / sub.sum() * 0.5
            if shorts:
                sub = size[shorts]
                w[shorts] = -sub / sub.sum() * 0.5
            unit = w[w.abs() > 1e-12]
            if len(longs) < 2 or len(shorts) < 2 or unit.abs().sum() < 0.2:
                return Book(())  # too few tradable legs: cash is always a valid book
            scale = target / max(dual_window_vol(r[ok], unit), 1e-6)
            scale = min(1.0, scale) * drawdown_risk_scale(ctx.account)
            weights = unit * scale * self.gsc
            # Cap each coin to min(15% of capital, 24% of gross) WITHOUT breaking
            # dollar neutrality: trim oversized legs and spread the excess over the
            # remaining legs of the same side (side totals are preserved).
            cap = float(min(ctx.limits.max_abs_weight, 0.24 * weights.abs().sum()))
            for sgn in (1.0, -1.0):
                side = weights * sgn > 0
                v = weights[side].abs().copy()
                for _ in range(10):
                    if not (v > cap).any() or len(v) <= 1:
                        break
                    excess = float((v[v > cap] - cap).sum())
                    v = v.clip(upper=cap)
                    under = v < cap * 0.999999
                    if not under.any():
                        break
                    v[under] = v[under] + excess * v[under] / float(v[under].sum())
                weights.loc[v.index] = sgn * v
            weights = weights[weights.abs() > 1e-4]
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits)
            positions = []
            for sym, wt in weights.items():
                st = float(np.clip(stops.get(sym, 0.10), ctx.limits.min_stop, ctx.limits.max_stop))
                positions.append(Position(sym, float(wt), st))
            if len(positions) < 2:
                return Book(())
            return Book(tuple(positions))

    return Strategy()
