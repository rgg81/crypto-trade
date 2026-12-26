"""Neutral relative value: multi-leg, factor-orthogonal cross-sectional statistical arbitrage.

Round 3 version: the round-2 construction - a weekly, dollar-neutral, factor-projected book on 40
perpetuals, with legs that earn in BOTH halves of the market capitalisation ladder - plus a
perpetual-funding leg, which is the one thing in this data that is paid to the book in cash rather than
only in prices. The official round-2 result was -1.26 (crash +0.42, rally -0.98, flat +0.23): the book
was long what the crowd was chasing, and a rebound squeezed it. Funding says who the crowd is, in
percent per year, so the trend legs now stop buying a chase that is expensive to own - and get paid
while they wait. See NOTES.md for the weight sensitivity, the cash-versus-information split, and the
reasons the numbers here are read as direction only.

Seven legs, each one an observable property of a coin's own recent history:

  imb672, fromhigh2016  - round 1: persistent taker-buy share over four weeks, and how much of a
                          coin's own twelve-week drawdown it has repaired.
  imb168                - the same demand measure over one week.
  flowres               - the part of the four-week taker-buy share that has NOT yet shown up in the
                          price (orderflow orthogonalised against the four-week return): demand being
                          absorbed rather than paid for.
  vwap168               - close versus the coin's own one-week volume-weighted average price,
                          sign-flipped: long what is underwater to the week's average paid.
  carry, carrychg       - the perpetual funding the crowd pays to hold each coin: the annualised rate
                          over the last week, taken by cross-sectional rank so no scale is fitted, and
                          the part of it that is new against the coin's own month, z-scored and clipped
                          at 2.5 - the size of the jump is the signal, its rank alone is not. Two
                          reasons this is the most general leg in the book. A positive rate is cash the
                          engine pays to the short side at every settlement, so being the other half of
                          a crowded long is income rather than a forecast; and the coin whose borrow is
                          dearest is the coin whose rally has the least fuel left, which is precisely
                          the name the price legs are about to buy.

Why funding joins price and flow: on the graded 40 the pair is worth +0.37 of Sharpe and on a stand-in
for the next 40 +0.37, and it is the only addition this round whose every cell - both groups, crash /
rally / flat - is positive on the visible years. On the thin group the flat-market cell goes from -0.00
to +0.44, by being paid rather than by being right, and its rally cell improves too, because a melt-up
of the crowded names is exactly what a flow-and-price trend book is short into. See NOTES.md.

Why these and not more of the first two: measured on a stand-in for the hidden second group (coins
ranked 41-80 by the same volume statistic the engine uses, on visible dates), `fromhigh2016` alone is
worth +0.06 cross-sectionally on the top 40 and -0.11 on the next 40 (-1.4 in rally quarters), while
`imb168`, `flowres` and `vwap168` are positive in both groups, in every visible year. Fading what is
rich against the week's average paid, and owning demand that the price has not yet accepted, is what
a thin book is paid for; that is a property of thinness, not of the visible years.

The rest is neutrality machinery: inverse-vol sizing, a least-disturbance projection that removes the
residual market-beta and realised-vol exposure of the book, a volatility target that respects the
book's twelve-week history as well as the last three weeks, a soft drawdown throttle, a market crash
de-risk, rank hysteresis measured on positions actually still open, and no trading of coins with a
delisting ahead of them.
"""

from __future__ import annotations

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
    stop_from_vol,
)

# --- structure: chosen for robustness, not fitted to the visible years ----------------------------
FLOW_WINDOW = 672         # orderflow imbalance: four weeks of hourly bars
FLOW_WINDOW_S = 168       # the short flow window: one week
REV_WINDOW = 336          # reversal: two weeks of hourly bars
VWAP_WINDOW = 168         # close versus the week's volume-weighted average price
HIGH_WINDOW = 2016        # proximity to the trailing high (round-1 leg, off by default)
BETA_WINDOW = 1008        # beta / volatility estimation
MIN_HISTORY = 720         # a coin needs ~30 days of bars before it is tradable
KEEP_BAND = 2.0           # hysteresis: an incumbent survives until rank n * band on its side
Z_CAP = 2.5               # cross-sectional z clipping
LOOKBACK = max(HIGH_WINDOW, BETA_WINDOW, FLOW_WINDOW) + 96

FUND_DAYS = (7, 28)          # funding is paid every 2-8 h; a week is the signal, a month the context
CARRY_MODE = "rank"          # rank-z: bounded, outlier-proof, no fitted scale
DEFAULT_LEGS = {"imb672": 1.0, "high2016": 1.0, "imb168": 1.0, "flowres": 1.0, "vwap168": 1.0,
                "carry": 1.0, "carrychg": 0.75}


def _zscore(row):
    out = np.full(np.shape(row), np.nan)
    ok = np.isfinite(row)
    if ok.sum() >= 6:
        s = float(row[ok].std())
        if s > 0:
            out[ok] = np.clip((row[ok] - float(row[ok].mean())) / s, -Z_CAP, Z_CAP)
    return out


def _residual(y, x):
    """cross-sectional part of y that is not explained by x."""
    out = np.array(y, float)
    ok = np.isfinite(y) & np.isfinite(x)
    if ok.sum() > 4:
        A = np.column_stack([np.ones(int(ok.sum())), x[ok]])
        out[ok] = y[ok] - A @ np.linalg.lstsq(A, y[ok], rcond=None)[0]
    return out


def _market_level(ret):
    step = np.nanmean(np.where(np.isfinite(ret), ret, 0.0), axis=1)
    return pd.Series(np.exp(np.cumsum(step)))


def build_strategy(configuration):
    per_side = int(configuration["per_side"])
    vol_window = int(configuration["vol_window_hours"])
    target = float(configuration["forecast_volatility"])
    stop_multiple = float(configuration["stop_multiple"])
    hedge_beta = bool(configuration["beta_neutralise"])
    # research overrides; the shipped configuration.json carries only the five parameters above
    legs = dict(configuration.get("legs", DEFAULT_LEGS))
    keep_band = float(configuration.get("keep_band", KEEP_BAND))
    side_gross = float(configuration.get("side_gross", 0.45))
    dd_mode = str(configuration.get("dd_mode", "soft"))
    crash_gate = float(configuration.get("crash_gate", 1.0))
    extra_factor = str(configuration.get("extra_factor", "vol"))
    sizing = str(configuration.get("sizing", "invvol"))
    room_c = float(configuration.get("room_c", 1.0))
    vol_ceiling = float(configuration.get("vol_ceiling", 0.0))
    vol_floor = float(configuration.get("vol_floor", 1.0))
    no_trade_band = float(configuration.get("no_trade_band", 0.0))
    score_orth = bool(configuration.get("score_orthogonalise", True))
    use_holdings = bool(configuration.get("use_holdings", True))
    skip_top = int(configuration.get("skip_top", 0))
    beta_factor = str(configuration.get("beta_factor", "ew"))
    health = configuration.get("health", None)
    flow_window = int(configuration.get("flow_window", FLOW_WINDOW))

    class Strategy:
        def __init__(self):
            self.previous: dict[str, float] = {}
            self.pnl: list[float] = []
            self.last_equity = None

        # ---------------------------------------------------------------------- features
        def _measure(self, ctx):
            close = ctx.bars("close", hours=LOOKBACK).to_numpy(float)
            quote = ctx.bars("quote_volume", hours=LOOKBACK).to_numpy(float)
            taker = ctx.bars("taker_buy_quote_volume", hours=LOOKBACK).to_numpy(float)
            names = [m.symbol for m in ctx.universe if m.rank > skip_top]
            with np.errstate(all="ignore"):
                logc = np.log(np.where(close > 0, close, np.nan))
                ret = np.diff(logc, axis=0)
            alive = (
                (np.isfinite(logc).sum(axis=0) >= MIN_HISTORY)
                & np.isfinite(logc[-1])
                & (close[-1] > 0)
            )
            keep = [i for i in range(len(names)) if alive[i]]
            if len(keep) < 2 * per_side:
                return None
            logc, ret = logc[:, keep], ret[:, keep]
            q = np.where(np.isfinite(quote[:, keep]) & (quote[:, keep] > 0), quote[:, keep], np.nan)
            t = np.where(np.isfinite(taker[:, keep]) & (taker[:, keep] > 0), taker[:, keep], np.nan)

            def share(window):
                return np.nansum(t[-window:], axis=0) / np.maximum(
                    np.nansum(q[-window:], axis=0), 1e-12
                )

            num, den = np.nansum(close[-VWAP_WINDOW:] * q[-VWAP_WINDOW:], axis=0), np.nansum(
                q[-VWAP_WINDOW:], axis=0
            )
            with np.errstate(all="ignore"):
                vwap_gap = logc[-1] - np.log(np.where(den > 0, num / np.maximum(den, 1e-12), np.nan))
            fund = {}
            for days in FUND_DAYS:
                try:
                    rows = ctx.funding(days=days)
                except Exception:
                    rows = None
                if rows is None or len(rows) == 0:
                    fund[days] = pd.Series(dtype=float)
                    continue
                cut = ((rows["funding_time"] >= (ctx.decision_time - pd.Timedelta(days=days)))
                & (rows["funding_time"] < ctx.decision_time))
                rows = rows[cut]
                if len(rows):
                    s = rows.groupby("symbol")["rate"].sum() * (365.0 / days)
                    fund[days] = s.where(np.abs(s) < 3.0)  # a week of 300%/yr is a data glitch
                else:
                    fund[days] = pd.Series(dtype=float)

            return {
                "cols": [names[i] for i in keep],
                "fund7": fund[FUND_DAYS[0]].reindex(names).to_numpy(float)[keep]
                if len(fund[FUND_DAYS[0]])
                else np.full(len(keep), np.nan),
                "fund28": fund[FUND_DAYS[1]].reindex(names).to_numpy(float)[keep]
                if len(fund[FUND_DAYS[1]])
                else np.full(len(keep), np.nan),
                "flow": share(flow_window),
                "flow_s": share(FLOW_WINDOW_S),
                "rev": logc[-1] - logc[-1 - REV_WINDOW],
                "ret_long": logc[-1] - logc[-1 - flow_window],
                "vwap": vwap_gap,
                "vol": np.nanstd(ret[-vol_window:], axis=0) * np.sqrt(24 * 365),
                "vol_all": np.nanstd(ret, axis=0) * np.sqrt(24 * 365),
                "near_high": logc[-1] - np.nanmax(logc[-HIGH_WINDOW:], axis=0),
                "ret": ret,
                "market": np.nanmean(ret, axis=1),
            }

        @staticmethod
        def _betas(ret, market):
            out = np.ones(ret.shape[1])
            xm = market[-BETA_WINDOW:]
            for j in range(ret.shape[1]):
                x = ret[-BETA_WINDOW:, j]
                ok = np.isfinite(x) & np.isfinite(xm)
                if ok.sum() < 120:
                    continue
                d = float(np.var(xm[ok]))
                if d > 0:
                    out[j] = float(np.cov(x[ok], xm[ok])[0, 1]) / d
            return np.clip(out, -0.5, 3.5)

        # ------------------------------------------------------------------------ book
        def _picks(self, ranking, held):
            longs, shorts = [], []
            order = list(ranking.index)
            lrank = {s: i for i, s in enumerate(order[::-1])}
            srank = {s: i for i, s in enumerate(order)}
            for symbol, weight in held.items():
                if symbol in lrank:
                    (longs if weight > 0 else shorts).append(symbol)
            longs = sorted([s for s in longs if lrank[s] < per_side * keep_band], key=lrank.get)[:per_side]
            shorts = sorted([s for s in shorts if srank[s] < per_side * keep_band], key=srank.get)[:per_side]
            chosen = set(longs) | set(shorts)
            for symbol in order[::-1]:
                if len(longs) >= per_side:
                    break
                if symbol not in chosen:
                    longs.append(symbol)
                    chosen.add(symbol)
            for symbol in order:
                if len(shorts) >= per_side:
                    break
                if symbol not in chosen:
                    shorts.append(symbol)
                    chosen.add(symbol)
            return longs, shorts

        @staticmethod
        def _neutral(w, loadings, cap, rounds=6):
            """least-disturbance projection: removes the listed factor exposures from the book.

            Each name is moved as little as possible relative to its own size, and the residual
            weight never exceeds `cap`, so the traded spread stays the one the signal selected.
            """
            x = w.to_numpy(float)
            v = np.maximum(np.abs(x), 1e-6)
            A = np.column_stack([np.ones(len(x))] + list(loadings))
            D = np.diag(v**2)
            for _ in range(rounds):
                M = A.T @ D @ A
                try:
                    lam = np.linalg.solve(M, A.T @ x)
                except np.linalg.LinAlgError:
                    break
                x = x - D @ (A @ lam)
                over = np.abs(x) > cap
                if over.any():
                    x[over] = np.sign(x[over]) * cap[over]
            return pd.Series(x, index=w.index)

        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            try:
                return self._decide(ctx)
            except Exception:
                return Book(())  # cash is always valid; never reuse last week's book

        def _decide(self, ctx):
            self._track_pnl(ctx)
            got = self._measure(ctx)
            if got is None:
                return Book(())
            cols = got["cols"]
            banned = self._banned(ctx)
            vol = got["vol"]
            weekly_all = np.maximum(vol, 1e-9) / np.sqrt(52.0)
            room_all = float(ctx.limits.max_stop) / np.maximum(weekly_all, 1e-9)
            ok = np.array(
                [
                    cols[i] not in banned
                    and np.isfinite(vol[i])
                    and vol[i] > 0
                    and (vol_ceiling <= 0 or room_all[i] >= vol_ceiling)
                    for i in range(len(cols))
                ]
            )
            if ok.sum() < 2 * per_side:
                return Book(())
            cols = [c for c, k in zip(cols, ok) if k]
            vol = vol[ok]
            ret = got["ret"][:, ok]
            zs = {
                "imb168": _zscore(got["flow_s"][ok]),
                "imb672": _zscore(got["flow"][ok]),
                "flowres": _residual(_zscore(got["flow"][ok]), _zscore(got["ret_long"][ok])),
                "rev336": -_zscore(got["rev"][ok]),
                "rev168": -_zscore(got["rev"][ok] * 0.5),  # same window, kept for sweeps
                "vwap168": -_zscore(got["vwap"][ok]),
                "high2016": _zscore(got["near_high"][ok]),
                "vol-": -_zscore(vol),
            }
            # ---- crowding / carry: short what the crowd pays to hold, long what it pays to leave
            f7, f28 = got["fund7"][ok], got["fund28"][ok]
            okf = np.isfinite(f7)
            if okf.sum() >= 12:
                r = np.full(len(cols), np.nan)
                ranks = pd.Series(f7[okf]).rank(pct=True).to_numpy(float)
                r[okf] = (ranks - 0.5) * 2.5
                zs["carry"] = -r
                if np.isfinite(f28).sum() >= 12:
                    # a spike relative to the coin's own month: crowding that just arrived
                    d = f7 - f28
                    okd = np.isfinite(d)
                    if okd.sum() >= 12:
                        rd = np.full(len(cols), np.nan)
                        rd[okd] = _zscore(d[okd])
                        zs["carrychg"] = -rd
                    zs["carry28"] = -pd.Series(f28).rank(pct=True).mul(2.5).sub(1.25).to_numpy(float)

            score = np.zeros(len(cols))
            for name, weight in legs.items():
                if weight and name in zs:
                    score = score + float(weight) * np.nan_to_num(zs[name], nan=0.0)
            score = np.where(np.isfinite(score), score, np.nan)
            if score_orth:
                score = _residual(score, _zscore(vol))
            ranking = pd.Series(score, index=cols).dropna().sort_values()
            if len(ranking) < 2 * per_side:
                return Book(())
            longs, shorts = self._picks(ranking, self._held(ctx))
            if not longs or not shorts:
                return Book(())
            index = {s: i for i, s in enumerate(cols)}
            weekly = np.maximum(vol, 1e-3) / np.sqrt(52.0)
            # the engine caps every stop at ctx.limits.max_stop: on a coin whose weekly noise is
            # larger than that, the mandatory stop sits inside one standard deviation and the
            # position is a coin-flip that has to be paid for twice. Price that risk, and refuse
            # the coins where it dominates. Neither number is a market forecast.
            room = np.sqrt(2.0) * weekly / max(float(ctx.limits.max_stop), 1e-6)
            hit = np.exp(-1.0 / np.maximum(room, 1e-6) ** 2)  # ~ P(one-sided barrier hit in a week)
            penalty = np.clip(1.0 - room_c * hit, 0.2, 1.0)
            if sizing == "equal":
                inv = np.ones_like(vol)
            elif sizing == "sqrt":
                inv = 1.0 / np.sqrt(np.maximum(vol, 1e-3))
            elif sizing == "room":
                inv = penalty / np.maximum(vol, 1e-3)
            else:
                inv = 1.0 / np.maximum(vol, 1e-3)
            book_weights = {}
            for side, members in ((1.0, longs), (-1.0, shorts)):
                size = np.array([inv[index[s]] for s in members], float)
                size = size / size.sum() * side_gross
                book_weights.update(dict(zip(members, side * size)))
            w = pd.Series(book_weights, dtype=float)
            if hedge_beta:
                factor = np.nanmean(ret, axis=1)
                if beta_factor == "btc":
                    try:
                        btc = ctx.benchmark("BTC", "close", hours=LOOKBACK).to_numpy(float)
                        factor = np.diff(np.log(np.where(btc > 0, btc, np.nan)), axis=0)[-ret.shape[0]:]
                    except Exception:
                        factor = np.nanmean(ret, axis=1)
                betas = self._betas(ret, factor)
                chosen = np.array([index[s] for s in w.index])
                loadings = [np.nan_to_num(betas[chosen], nan=1.0)]
                if extra_factor == "vol":
                    loadings.append(np.nan_to_num(vol[chosen], nan=1.0))
                elif extra_factor == "beta2":
                    loadings.append(np.nan_to_num(betas[chosen], nan=1.0) ** 2)
                w = self._neutral(w, loadings, w.abs() * 3.0)
                gross = float(w.abs().sum())
                if gross > 2 * side_gross:
                    w = w * (2 * side_gross) / gross
            returns = pd.DataFrame(ret, columns=cols)
            forecast = max(dual_window_vol(returns, w), 1e-6)
            if vol_floor > 0:
                # the last three weeks are not a forecast: require the book to also respect its own
                # longer history, which is what thins out sizing on a universe of one-week miracles
                sub = returns.reindex(columns=w.index).fillna(0.0).to_numpy(float)
                long_vol = float((sub @ w.to_numpy(float)).std(ddof=1) * np.sqrt(24 * 365))
                forecast = max(forecast, vol_floor * long_vol)
            scale = min(1.0, target / forecast)
            if dd_mode == "sdk":
                scale *= drawdown_risk_scale(ctx.account)
            elif dd_mode == "soft":
                scale *= 0.5 + 0.5 * drawdown_risk_scale(ctx.account)
            elif dd_mode == "health":
                scale *= 0.5 + 0.5 * drawdown_risk_scale(ctx.account)
                scale *= factor_health_scale(self.pnl, **health)
            if crash_gate > 0:
                scale *= 1.0 - crash_gate * (1.0 - crash_de_risk_scale(_market_level(ret)))
            w = w * scale
            if no_trade_band > 0:
                held = self._held(ctx)
                for symbol in list(w.index):
                    cur = float(held.get(symbol, 0.0))
                    if cur * w[symbol] > 0 and abs(w[symbol] - cur) <= no_trade_band * abs(cur):
                        w[symbol] = cur  # re-marking inside the band is churn, not information
            w = enforce_exposure_limits(w, ctx.limits)
            if w.empty:
                return Book(())
            self.previous = w.to_dict()
            daily = pd.Series(vol, index=cols).reindex(w.index) / np.sqrt(365)
            stops = stop_from_vol(daily, stop_multiple, limits=ctx.limits)
            return Book(
                tuple(
                    Position(
                        str(symbol),
                        float(weight),
                        float(np.clip(stops[symbol], ctx.limits.min_stop, ctx.limits.max_stop)),
                    )
                    for symbol, weight in sorted(w.items())
                )
            )

        def _track_pnl(self, ctx):
            """the book's own realised weekly P&L, for the health throttle."""
            try:
                equity = float(ctx.account.equity)
            except Exception:
                equity = 0.0
            if self.last_equity and np.isfinite(self.last_equity) and self.last_equity > 0:
                self.pnl.append(equity / self.last_equity - 1.0)
                if len(self.pnl) > 40:
                    del self.pnl[: len(self.pnl) - 40]
            self.last_equity = equity

        def _held(self, ctx):
            """what is actually still open: a position closed by its stop does not come back
            automatically next week, it has to re-qualify on its rank."""
            if use_holdings:
                try:
                    return {p.symbol: float(p.weight) for p in ctx.account.positions}
                except Exception:
                    return self.previous
            return self.previous

        def _banned(self, ctx):
            """coins whose delisting/swap settlement is still ahead of us are not traded."""
            try:
                notes = ctx.notices()
            except Exception:
                return set()
            if notes is None or len(notes) == 0:
                return set()
            try:
                settle = pd.to_datetime(notes["settlement_at"], utc=True, errors="coerce")
                pending = settle.isna() | (settle > ctx.decision_time)
                return set(notes.loc[pending, "symbol"])
            except Exception:
                return set(notes["symbol"])

    return Strategy()
