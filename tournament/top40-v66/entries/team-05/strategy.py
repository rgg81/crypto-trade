"""late_followers: the leader's move that a slow follower has not yet paid.

Per coin, from the past only:
  * beta_i = slope of the coin's hourly returns on the BTC/ETH blend (window beta_hours)
  * M      = the blend's cumulative move over the last gap_hours (the delivery window)
  * own_i  = the coin's own cumulative move over the same window
  * z_i    = (beta_i * M - own_i) / (sigma_i * sqrt(gap_hours))      -- the unpaid debt

Long the most overdue followers, short the coins that already ran ahead of what the
leaders explain. A coin already held keeps its place while its rank stays inside the
band (keep), because a weekly book cannot pay for a weekly reshuffle.
"""

import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
)

STOP_MULTIPLE = 3.0


def build_strategy(configuration):
    gap_hours = int(configuration["gap_hours"])
    beta_hours = int(configuration["beta_hours"])
    per_side = int(configuration["per_side"])
    target = float(configuration["vol_target"])
    keep = float(configuration["keep"])

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            need = int(min(17520, beta_hours + 400))
            close = ctx.bars("close", hours=need)
            close = close.where(np.isfinite(close) & (close > 0.0))
            coins = list(close.columns)
            if len(coins) < 6:
                return Book(())
            R = np.log(close).diff().to_numpy(float)
            T = R.shape[0]
            leader = 0.5 * (
                np.log(ctx.benchmark("BTC", "close", hours=need)).diff().to_numpy(float)
                + np.log(ctx.benchmark("ETH", "close", hours=need)).diff().to_numpy(float)
            )
            hist = R[max(0, T - beta_hours):]
            lead = leader[max(0, T - beta_hours):]

            # --- who follows whom ---
            ok = np.isfinite(hist) & np.isfinite(lead[:, None])
            n = ok.sum(0).astype(float)
            x = np.where(ok, hist, 0.0)
            y = np.where(ok, lead[:, None], 0.0)
            sx = x.sum(0)
            den = n * (x * x).sum(0) - sx**2
            beta = np.where(
                (den > 0) & (n >= 0.5 * len(lead)),
                (n * (x * y).sum(0) - sx * y.sum(0)) / np.where(den > 0, den, 1.0),
                np.nan,
            )
            beta = np.clip(beta, 0.0, 3.0)
            sd = np.nanstd(hist, axis=0)

            # --- the debt over the delivery window ---
            tail = slice(max(0, T - gap_hours), T)
            piece = R[tail]
            covered = np.isfinite(piece).sum(0) >= 0.6 * piece.shape[0]
            own = np.where(covered, np.nansum(piece, axis=0), np.nan)
            M = float(np.nansum(leader[tail]))
            noise = np.where(sd > 0, sd * (gap_hours ** 0.5), np.nan)
            z = (beta * M - own) / noise

            daily = pd.Series(sd * (24.0 ** 0.5), index=coins)
            score = pd.Series(z, index=coins).where(
                covered & np.isfinite(daily.to_numpy()) & (daily.to_numpy() > 0)
            ).dropna()
            if len(score) < 8:
                return Book(())

            # --- pick the book, with a band so names are not churned weekly ---
            order = list(score.sort_values().index)          # weakest first
            tot = len(order)
            n_side = min(per_side, tot // 2)
            band = min(tot - n_side, max(n_side, round(n_side * keep)))
            prev = ({p.symbol: p.weight for p in ctx.previous_book.positions}
                    if ctx.previous_book is not None else {})
            longs_all, shorts_all = list(reversed(order)), order
            rl = {s: i for i, s in enumerate(longs_all)}
            rs = {s: i for i, s in enumerate(shorts_all)}
            lp = [s for s in longs_all if prev.get(s, 0.0) > 0 and rl[s] < band]
            lp += [s for s in longs_all if s not in lp]
            sp = [s for s in shorts_all if prev.get(s, 0.0) < 0 and rs[s] < band]
            sp += [s for s in shorts_all if s not in sp]
            longs, shorts = lp[:n_side], sp[:n_side]

            size = pd.Series(0.0, index=coins)
            for names, sgn in ((longs, 1.0), (shorts, -1.0)):
                if not names:
                    continue
                w = 1.0 / daily[names].clip(lower=1e-4)
                size[names] = sgn * 0.5 * (w / w.sum()).to_numpy()
            if not np.isfinite(size).all() or size.abs().sum() <= 0:
                return Book(())
            unit = size / size.abs().sum()
            vol = dual_window_vol(pd.DataFrame(R, index=close.index, columns=coins), unit)
            if not np.isfinite(vol) or vol <= 0:
                return Book(())
            scale = min(1.0, target / float(vol)) * drawdown_risk_scale(ctx.account)
            weights = enforce_exposure_limits(unit * scale, ctx.limits)
            stops = stop_from_vol(daily, STOP_MULTIPLE, limits=ctx.limits)
            positions = []
            for symbol, weight in sorted(weights.items()):
                if abs(weight) < 1e-4:
                    continue
                stop = stops.get(symbol, np.nan)
                stop = float(ctx.limits.max_stop) if not np.isfinite(stop) else float(stop)
                positions.append(Position(str(symbol), float(weight), float(stop)))
            return Book(tuple(positions)) if positions else Book(())

    return Strategy()
