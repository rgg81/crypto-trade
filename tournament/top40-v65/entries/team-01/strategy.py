"""Trend family: BTC-residualised idiosyncratic trend, smoothness- and crowding-aware.

Weights are fractions of capital.  Longs are the coins with the strongest *and smoothest*
positive BTC-residual trend, with the crowding penalty (funding paid by longs) taken off;
shorts are the mirror.  The book is close to dollar-neutral and is scaled down (never
flipped) outside a confirmed broad uptrend, with acute-crash de-risking, dual-horizon
volatility targeting, per-coin share limits and an account drawdown throttle.

See NOTES.md for the reasoning.  Every failure path returns Book(()) (cash), which is
always valid; only symbols in this week's universe are ever used.
"""

import math

import numpy as np
import pandas as pd

from t62sdk import Book, Position, drawdown_risk_scale, factor_health_scale, funding_annualised

# ---- structural constants (deliberately blunt; not tuned per year) -------------
MAX_GROSS = 0.90           # of capital, before volatility targeting
SHARE_CAP = 0.20           # largest coin as a share of what is invested (rule: 0.25)
NET_RATIO_CAP = 0.30       # |longs-shorts| / gross (rule: 0.50; stops can widen it)
WEIGHT_CAP = 0.13          # of capital (rule: 0.15)
MIN_WEIGHT = 2e-3          # dust filter
ENTRY_BUFFER = 1.7         # keep a name until it falls outside this rank multiple
STOP_MULT = 3.0            # stop distance = this many weekly sigmas (x STOP_MULT)
STOP_FLOOR, STOP_CEIL = 0.08, 0.18
SMOOTH_WEIGHT = 0.6        # weight on idiosyncratic trend path efficiency
FUND_ASYM = 1.0            # <1: damp the crowding term's boost for long-side (negative-funding) names
BREADTH_FLOOR = 0.5        # blend towards equal weight if the book is too thin
VOL_LOOKBACK_HOURS = 24 * 45
STATE_DOWN = 0.10          # gross scale in the falling regime (crash/bear neutrality)
DOWN_TILT = 0.30           # >0: short-lean the split in the falling regime
LEG_HEALTH = 1             # 1: scale each leg by its own recent weekly track record


def _num(config, key, default):
    try:
        value = float(config.get(key, default))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def _daily(frame, rule="last"):
    if frame is None or frame.size == 0:
        return frame
    return frame.resample("1D").agg(rule)


def _xs_zscore(row):
    """Rank-based cross-sectional score in [-1, 1]: robust to fat tails and small n."""
    row = pd.Series(row, dtype=float).replace([np.inf, -np.inf], np.nan)
    if row.notna().sum() < 4:
        return pd.Series(0.0, index=row.index)
    return (2.0 * (row.rank(pct=True, na_option="keep") - 0.5)).fillna(0.0)


def _window_frame(log, daily_ret, bench_log, bench_ret, beta, weekly_scale, days, need_frac):
    """Risk-adjusted BTC-residual trend and its path efficiency over `days` (NaN-safe)."""
    need = max(5, int(need_frac * days))
    have = daily_ret.notna().rolling(days, min_periods=1).sum()
    move = (log - log.shift(days)) - beta.mul(bench_log - bench_log.shift(days), axis=0)
    resid_daily = daily_ret.sub(beta.mul(bench_ret, axis=0), fill_value=np.nan)
    path = resid_daily.abs().rolling(days, min_periods=need).sum()
    trend = move.div(weekly_scale * math.sqrt(days / 7.0), axis=1)
    smooth = (move / path.replace(0, np.nan)).clip(-1.0, 1.0)
    ok = (have >= need) & np.isfinite(move) & np.isfinite(trend) & np.isfinite(smooth)
    return trend.where(ok), smooth.where(ok)


def _features(daily_close, bench_close, funding_ann, cfg):
    """Return (score, weekly_sigma) as Series over symbols."""
    fast = min(max(int(_num(cfg, "fast_days", 21)), 7), 60)
    slow = min(max(int(_num(cfg, "slow_days", 63)), fast + 14), 150)
    crowding_weight = _num(cfg, "crowding_weight", 0.35)

    log = np.log(daily_close.where(daily_close > 0))
    daily_ret = log.diff()
    bench_log = np.log(bench_close.where(bench_close > 0))
    bench_ret = bench_log.diff().reindex(daily_ret.index)

    vol = daily_ret.ewm(halflife=21, min_periods=12).std() * math.sqrt(365.0)
    vol = vol.ffill().clip(lower=0.15, upper=4.0)
    weekly_sigma = (vol / math.sqrt(365.0) * math.sqrt(7.0)).clip(0.03, 0.45)

    # beta against the benchmark: rolling covariance / variance, shrunk towards one
    window = 90
    bmean = bench_ret.rolling(window, min_periods=45).mean()
    bdev = bench_ret - bmean
    bvar = (bdev * bdev).rolling(window, min_periods=45).mean()
    covs = {}
    for name in daily_ret.columns:
        xdev = daily_ret[name] - daily_ret[name].rolling(window, min_periods=45).mean()
        covs[name] = (xdev * bdev).rolling(window, min_periods=45).mean()
    cov = pd.DataFrame(covs, index=daily_ret.index)
    beta = (cov.div(bvar.replace(0, np.nan), axis=0)).clip(0.25, 2.2).ffill().fillna(1.0)

    t_fast, s_fast = _window_frame(log, daily_ret, bench_log, bench_ret, beta,
                                   weekly_sigma, fast, 0.6)
    t_slow, s_slow = _window_frame(log, daily_ret, bench_log, bench_ret, beta,
                                   weekly_sigma, slow, 0.7)
    trend = 0.65 * t_fast + 0.35 * t_slow
    smooth = 0.65 * s_fast + 0.35 * s_slow
    crowd = funding_ann.reindex(daily_close.columns).clip(-1.0, 1.0)
    crowd_z = _xs_zscore(crowd)
    if FUND_ASYM != 1.0:
        crowd_z = crowd_z.where(crowd >= 0, crowd_z * FUND_ASYM)

    score = (
        _xs_zscore(trend.iloc[-1])
        + SMOOTH_WEIGHT * _xs_zscore(smooth.iloc[-1])
        - crowding_weight * crowd_z
    )
    live = t_fast.notna().iloc[-1] | t_slow.notna().iloc[-1]
    score = score.where(live & np.isfinite(trend.iloc[-1]) & np.isfinite(smooth.iloc[-1]))
    return score, weekly_sigma.iloc[-1]


def _regime(bench_close, daily_close):
    """(state, crash): 1.0 in a confirmed broad uptrend, 0.55 neutral, 0.25 falling."""
    if bench_close is None or len(bench_close.dropna()) < 200:
        return 0.55, 1.0
    clean = bench_close.dropna()
    price = float(clean.iloc[-1])
    ma_fast = float(clean.tail(50).mean())
    ma_slow = float(clean.tail(180).mean())
    move7 = price / float(clean.iloc[-8]) - 1.0 if len(clean) > 8 else 0.0
    move60 = price / float(clean.iloc[-61]) - 1.0 if len(clean) > 61 else 0.0
    up = price >= ma_fast >= ma_slow and move60 > 0.0
    falling = (price < ma_fast and move60 < -0.10) or move7 < -0.15
    breadth = 0.5
    if daily_close is not None and len(daily_close) > 22:
        move = daily_close.iloc[-1] / daily_close.iloc[-22] - 1.0
        move = move.replace([np.inf, -np.inf], np.nan).dropna()
        if len(move) >= 10:
            breadth = float((move > 0).mean())
    if falling:
        state = STATE_DOWN
    elif up and breadth >= 0.45:
        state = 1.0
    else:
        state = 0.55
    crash = 1.0 if move7 > -0.06 else max(0.35, 1.0 + move7 / 0.2)
    return state, crash


def _project(weights, gross_cap):
    """Enforce per-coin share of invested, per-coin weight, net/gross, gross and breadth.

    Dust is never dropped wholesale: at down-regime gross levels a per-name MIN_WEIGHT
    filter can delete an entire leg and break the net/gross cap (rules allow min_abs 0).
    """
    w = pd.Series(weights, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()
    w = w[w.abs() > 1e-9]
    if w.empty:
        return pd.Series(dtype=float)
    for _ in range(24):
        gross = float(w.abs().sum())
        if gross <= 1e-9:
            return pd.Series(dtype=float)
        cap = min(WEIGHT_CAP, SHARE_CAP * gross)
        if float(w.abs().max()) > cap:
            w = w.clip(-cap, cap)
            continue
        gross = float(w.abs().sum())
        longs, shorts = float(w[w > 0].sum()), float(-w[w < 0].sum())
        room = NET_RATIO_CAP * gross
        if longs - shorts > room and longs > 0:
            w[w > 0] = w[w > 0] * (shorts + room) / longs
            continue
        if shorts - longs > room and shorts > 0:
            w[w < 0] = w[w < 0] * (longs + room) / shorts
            continue
        if gross > gross_cap:
            w = w * (gross_cap / gross)
            continue
        shares = w.abs() / gross
        effective = 1.0 / float((shares ** 2).sum())
        if effective < BREADTH_FLOOR * float(len(w)):
            flat = np.sign(w) * gross / float(len(w))
            w = (w + flat) / 2.0
            continue
        break
    if float(w.abs().sum()) > gross_cap:
        w = w * (gross_cap / float(w.abs().sum()))
    return w


def build_strategy(configuration):
    cfg = dict(configuration or {})
    per_side = int(max(4, min(16, _num(cfg, "per_side", 9))))
    target_vol = min(max(_num(cfg, "target_volatility", 0.10), 0.03), 0.22)
    lookback_days = int(min(560, max(240, int(_num(cfg, "slow_days", 63)) + 170)))

    class Strategy:
        def __init__(self):
            self.held_long, self.held_short = [], []
            self.prev_px, self.hist_long, self.hist_short = None, [], []

        def decide(self, ctx):
            try:
                return self._decide(ctx)
            except Exception:
                self.held_long, self.held_short = [], []
                return Book(())

        def _pick(self, score, held, side):
            """Names from the correct end of `score`; a name is only taken if its own
            score has the right sign (so a thin list cannot flip the leg)."""
            room = max(per_side, int(round(per_side * ENTRY_BUFFER)))
            key = score if side > 0 else -score
            order = key.sort_values(ascending=False)
            ranked = [s for s in order.index[:room] if np.isfinite(score.get(s, np.nan))]
            keep = [s for s in held if s in ranked]
            chosen = list(keep[:per_side])
            for symbol in ranked:
                if len(chosen) >= per_side:
                    break
                if symbol not in chosen:
                    chosen.append(symbol)
            return [s for s in chosen if side * float(score.get(s, 0.0)) > 0.0]

        def _decide(self, ctx):
            account = getattr(ctx, "account", None)
            if account is not None and bool(getattr(account, "halted", False)):
                return Book(())
            universe = list(dict.fromkeys(member.symbol for member in ctx.universe))
            if len(universe) < 2 * per_side + 2:
                return Book(())

            hours = 24 * lookback_days
            close = _daily(ctx.bars("close", hours=hours))
            if close is None or close.shape[1] == 0:
                return Book(())
            close = close.loc[:, [s for s in universe if s in close.columns]]
            close = close.loc[:, ~np.array(close.columns.duplicated())]
            fresh = np.isfinite(close.tail(3).to_numpy(dtype=float)).any(axis=0)
            close = close.loc[:, fresh]
            if close.shape[1] < 2 * per_side + 2:
                return Book(())
            bench = _daily(ctx.benchmark("BTC", "close", hours=hours))
            bench = bench.reindex(close.index).ffill()

            # leg track record: realised weekly return of each side of last week's book
            px_now = close.iloc[-1]
            prev = getattr(ctx, "previous_book", None)
            if LEG_HEALTH and prev is not None and self.prev_px is not None:
                r = (px_now / self.prev_px - 1.0).replace([np.inf, -np.inf], np.nan)
                pos = list(getattr(prev, "positions", ()) or ())
                for side, hist in ((1.0, self.hist_long), (-1.0, self.hist_short)):
                    wd = {p.symbol: side * float(p.weight) for p in pos
                          if side * float(p.weight) > 0.0}
                    names = [s for s in wd if s in r.index and np.isfinite(r[s])]
                    gsum = float(sum(wd[s] for s in names))
                    if len(names) >= 3 and gsum > 1e-9:
                        hist.append(float(sum(wd[s] * float(r[s]) for s in names) / gsum))
                        del hist[:-12]
            self.prev_px = px_now

            rows = ctx.funding(days=21, symbols=universe)
            if rows is not None and len(rows):
                annual = funding_annualised(rows, days=21) / 3.0  # keep in a 0..1-ish band
                annual = annual[annual.index.isin(close.columns)]
            else:
                annual = pd.Series(0.0, index=close.columns)

            score, weekly_sig = _features(close, bench, annual, cfg)
            score = score.reindex(close.columns).dropna()
            score = score[~np.array(score.index.duplicated())]
            weekly_sig = weekly_sig[~np.array(weekly_sig.index.duplicated())]
            if len(score) < 2 * per_side + 2:
                return Book(())

            longs = self._pick(score, self.held_long, +1)
            shorts = self._pick(score, self.held_short, -1)
            shorts = [s for s in shorts if s not in longs]
            if len(longs) < 4 or len(shorts) < 4:
                self.held_long, self.held_short = [], []
                return Book(())
            self.held_long, self.held_short = longs, shorts

            state, crash = _regime(bench, close)
            if state >= 1.0:
                tilt = 0.10
            elif state <= STATE_DOWN + 1e-9:
                tilt = -DOWN_TILT
            else:
                tilt = 0.0
            hs_l = factor_health_scale(self.hist_long) if LEG_HEALTH else 1.0
            hs_s = factor_health_scale(self.hist_short) if LEG_HEALTH else 1.0
            shares = {s: 0.5 * (1.0 + tilt) * hs_l for s in longs}
            for s in shorts:
                shares[s] = -0.5 * (1.0 - tilt) * hs_s
            risk = 1.0 / weekly_sig[longs + shorts].clip(lower=0.02, upper=0.5)
            unit = {}
            for group in (longs, shorts):
                total = float(risk[group].sum())
                if not np.isfinite(total) or total <= 0:
                    return Book(())
                for symbol in group:
                    unit[symbol] = shares[symbol] * float(risk[symbol] / total)
            unit = pd.Series(unit, dtype=float)

            # size: dual-horizon volatility target, regime scale, crash de-risk, dd throttle
            hourly = ctx.bars("close", hours=min(hours, VOL_LOOKBACK_HOURS))
            hourly = hourly[unit.index.intersection(hourly.columns)].pct_change()
            hourly = hourly.replace([np.inf, -np.inf], np.nan).fillna(0.0)
            vector = unit.to_numpy(dtype=float)
            ann = math.sqrt(24.0 * 365.0)
            short_tail = hourly.tail(24 * 21).to_numpy(dtype=float) @ vector
            long_tail = hourly.to_numpy(dtype=float) @ vector
            v_short = float(np.std(short_tail, ddof=1)) * ann if len(short_tail) > 48 else 0.4
            v_long = float(np.std(long_tail, ddof=1)) * ann if len(long_tail) > 100 else v_short
            est = max(0.4 * v_long, 0.6 * v_short, 0.04)
            gross = min(MAX_GROSS * state * crash, target_vol / est)
            gross *= drawdown_risk_scale(account)
            if not np.isfinite(gross) or gross <= 0.02:
                return Book(())
            weights = _project(unit * gross, MAX_GROSS * 0.97)
            if weights.empty or len(weights) < 8:
                return Book(())

            scale = 0.7 if crash < 1.0 else 1.0
            stops = (STOP_MULT * weekly_sig[weights.index] * scale).clip(STOP_FLOOR, STOP_CEIL)
            positions = []
            for symbol, value in weights.items():
                if not np.isfinite(value):
                    continue
                stop = float(stops.get(symbol, STOP_CEIL))
                if not np.isfinite(stop):
                    stop = STOP_CEIL
                stop = min(max(stop, float(ctx.limits.min_stop)), float(ctx.limits.max_stop))
                positions.append(Position(symbol, round(float(value), 6), round(stop, 6)))
            if len(positions) < 8:
                return Book(())
            return Book(tuple(sorted(positions, key=lambda p: p.symbol)))

    return Strategy()
