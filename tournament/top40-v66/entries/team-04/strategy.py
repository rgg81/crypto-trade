"""forced_trades — round 3: the forced seller's average price is the reference point.

A liquidation prints in the hourly tape of the coin it hits: an hour whose range and volume are far
above that coin's own norm.  What matters for the week after is not how violent that hour was - the
level of violence carries risk, not abnormality, and ranks ~zero once the engine's stop is priced -
but where the coin is NOW relative to the CLOSE of its worst hour.  That close is roughly the average
exit price of the forced seller, so it is a price the coin was pushed through, not a price it traded
at freely.

  CHANCE   - still BELOW it a week later.  The flush was not bought back, so the forced flow found
    no eager bid and the price has since been held under the sellers' own average.  The week's low
    is already made, which also means the mandatory stop sits behind a level the tape has tested.
  WARNING  - already reclaimed it.  The snapback has happened: the coin ran back above the forced
    seller's average, so whoever buys now is late and the reversion has already been paid for.

score = -z( current close - close of the coin's worst hour of the last two weeks, in raw price units )
(kept deliberately in dollar units: the round-4 small-coin holdout showed the dollar-scaled version
beats the scale-free log ratio on every cut - a forced print is a dollar event - see NOTES.md.)
ranked inside the week's own list, so no absolute level, no coin name and no date is ever used.
Round 2's ranking (violence now vs before, plus the one-sided up-spike minus down-spike asymmetry)
is still in the file behind the `amp_w` / `post_w` constants: setting them to 1.0 / 0.0 rebuilds it,
and that book replays at unique -0.26 against -0.14 for this one.

Only the calmer half of the list is ranked at all.  That is not a second idea: the same axis ranked
on the whole list is worth nothing (unique -0.46 in the stop-priced panel vs +0.48 in the calmer
half), because a coin that moves 18% inside the week gets stopped out on its own rebound, and the
aftermath of a forced trade is exactly a rebound trade.  Weights go like 1/daily-volatility so the
notional sits where the stop is least likely to be in the way.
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

BASE = 672            # hours of the coin's own history used as its baseline
SPIKE = 3.0           # a spike hour: volume and move both this many times the coin's own norm
FLOW = 0.10           # taker flow this one-sided counts as forced buying / forced selling
TILT = 1.0            # weights go like inverse daily volatility


def _traces(close, high, low, qvol, taker, win):
    """hourly bars -> per-coin forced-trade traces, all relative to the coin's own norm"""
    close = close.where(np.isfinite(close) & (close > 0))
    qvol = qvol.where(np.isfinite(qvol) & (qvol > 0))
    ret = np.log(close).diff()
    cur, old = slice(-win, None), slice(-win - BASE, -win)
    live = close.iloc[cur].notna().to_numpy(float)
    n = np.maximum(live.sum(axis=0), 1.0)
    c = close.iloc[cur].to_numpy(float)
    hi, lo = high.iloc[cur].to_numpy(float), low.iloc[cur].to_numpy(float)
    q, tb = qvol.iloc[cur].to_numpy(float), taker.iloc[cur].to_numpy(float)
    r = np.nan_to_num(ret.iloc[cur].to_numpy(float))
    with np.errstate(all="ignore"):
        qb = np.nanmedian(qvol.iloc[old].to_numpy(float), axis=0)
        rb = np.nanmedian(np.abs(ret.iloc[old].to_numpy(float)), axis=0)
        side = np.clip(2 * tb / np.where(q > 0, q, np.nan) - 1, -1, 1)
        vs = np.clip(np.nan_to_num(q / np.where(qb > 0, qb, np.nan), nan=0.0), 0, 50)
        rs = np.clip(np.nan_to_num(np.abs(r) / np.where(rb > 1e-9, rb, np.nan), nan=0.0), 0, 100)
        amp = np.clip(np.nan_to_num((hi - lo) / np.where(c > 0, c, np.nan), nan=0.0), 0, 1)
    hard = (((vs > SPIKE) & (rs > SPIKE)) & np.isfinite(r)).astype(float) * live
    side = np.nan_to_num(side) * live
    now = (np.arange(win - 1, -1, -1)[:, None] <= win // 2).astype(float)
    dn = hard * (side < -FLOW)
    up = hard * (side > FLOW)
    j = np.argmin(r, axis=0)                                  # the worst hour of the last two weeks
    worst = r[j, np.arange(r.shape[1])]                        # its size (negative = a flush hour)
    post = np.where(live[-1] > 0, c[-1] - c[j, np.arange(c.shape[1])], np.nan)  # log move since then
    out = {
        "post": post,
        "worst": worst,
        "now": (amp * live * now).sum(axis=0) / np.maximum((live * now).sum(axis=0), 1.0),
        "before": (amp * live * (1 - now)).sum(axis=0)
        / np.maximum((live * (1 - now)).sum(axis=0), 1.0),
        "all": (amp * live).sum(axis=0) / n,
        "dn_now": (dn * now).sum(axis=0),
        "dn_before": (dn * (1 - now)).sum(axis=0),
        "up_now": (up * now).sum(axis=0),
        "up_before": (up * (1 - now)).sum(axis=0),
        "dvol": np.nanstd(np.nan_to_num(ret.iloc[cur].to_numpy(float)), axis=0) * 24 ** 0.5,
    }
    out["ok"] = (n >= 0.6 * win) & (out["dvol"] > 0) & np.isfinite(out["all"]) & (qb > 0)
    return out


def _z(a):
    a = np.nan_to_num(a, nan=0.0)
    return (a - a.mean()) / (a.std() + 1e-12)


def build_strategy(configuration):
    win = int(configuration["window_hours"])
    per_side = int(configuration["per_side"])
    asym = float(configuration["asymmetry_weight"])
    target = float(configuration["forecast_volatility"])
    stop_mult = float(configuration["stop_multiple"])
    calm_half = str(configuration.get("universe_part", "calm")) == "calm"
    amp_w, post_w = 0.0, 1.0      # the round-3 ranking; round 2's is in research/st_r3.py

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            names = [m.symbol for m in ctx.universe]
            if not names:
                return Book(())
            hours = min(win + BASE, 17520)
            close = ctx.bars("close", hours=hours, symbols=names)
            tr = _traces(close, ctx.bars("high", hours=hours, symbols=names),
                         ctx.bars("low", hours=hours, symbols=names),
                         ctx.bars("quote_volume", hours=hours, symbols=names),
                         ctx.bars("taker_buy_quote_volume", hours=hours, symbols=names), win)
            ok = tr["ok"]
            if int(ok.sum()) < 2 * per_side + 2:
                return Book(())
            idx = np.flatnonzero(ok)
            if calm_half:                        # rank only where a stop is not in the way
                keep = max(int(0.5 * len(idx)), 2 * per_side + 2)
                idx = idx[np.argsort(tr["all"][idx], kind="stable")[:keep]]
            pos = {k: tr[k][idx] for k in
                   ("now", "before", "dn_now", "dn_before", "up_now", "up_before", "dvol",
                    "post", "worst")}
            forced_up = pos["up_now"] + pos["up_before"]
            forced_dn = pos["dn_now"] + pos["dn_before"]
            p = np.nan_to_num(pos["post"], nan=float(np.nanmedian(pos["post"])))
            score = amp_w * (-(2.0 * _z(pos["now"]) + _z(pos["before"]))
                             + asym * (_z(forced_up) - _z(forced_dn))) - post_w * _z(p)
            sc = pd.Series(score, index=np.array(names)[idx])
            sc = sc.replace([np.inf, -np.inf], np.nan).dropna().sort_values()
            if len(sc) < 2 * per_side:
                return Book(())
            longs, shorts = list(sc.index[-per_side:]), list(sc.index[:per_side])
            longs = [x for x in longs if x not in set(shorts)]
            dv = np.nan_to_num(pos["dvol"], nan=0.05)
            at = {s: dv[i] for i, s in enumerate(np.array(names)[idx])}
            wser = pd.Series(0.0, index=names)
            for grp, sign in ((longs, 1.0), (shorts, -1.0)):
                if not grp:
                    continue
                w = np.maximum(np.array([at.get(x, 0.05) for x in grp]), 1e-6) ** (-TILT)
                wser[grp] = sign * w / w.sum() * 0.5
            vol = dual_window_vol(np.log(close).diff(), wser[wser != 0])
            scale = 1.0 if not np.isfinite(vol) or vol <= 0 else min(1.0, target / vol)
            dd = drawdown_risk_scale(ctx.account)
            scale *= dd if np.isfinite(dd) else 1.0
            weights = enforce_exposure_limits(wser * scale, ctx.limits)
            weights = {k: float(v) for k, v in weights.items() if np.isfinite(v) and abs(v) > 1e-4}
            if not weights:
                return Book(())
            stops = stop_from_vol(pd.Series(np.nan_to_num(tr["dvol"], nan=0.05), index=names),
                                 stop_mult, limits=ctx.limits)
            positions = tuple(
                Position(sy, wt, float(np.clip(np.nan_to_num(float(stops[sy]), nan=0.12),
                                               ctx.limits.min_stop, ctx.limits.max_stop)))
                for sy, wt in sorted(weights.items())
            )
            return Book(positions)

    return Strategy()
