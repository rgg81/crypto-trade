"""v5 = round-3 book: same score as v4, wider no-trade band (deadband 0.70).

Round-3 change (see NOTES.md): the turnover deadband went 0.40 -> 0.70 of the
average target weight. The weekly target weights are estimated from only 40
names, so a band narrower than that estimation noise pays cost to chase noise.
Replay at official doubled costs: all +1.22, crash +1.71, rally +0.97,
flat +0.85 (was 0.68), DD 8.5% (was 8.9), turnover 7.9 (was 8.7). Plateau over
band 0.5-1.0 and over stop_mult 2-4; still +0.88 at 4x base costs with every
condition positive. Selection hysteresis, asymmetric bands, forced re-centering
and six extra microstructure legs were tested and rejected.

Round-2 changes vs v3 (see NOTES.md):
  * new legs from the IC study: range_eff (bar-range noise), maxret (lottery),
    impact (price impact per unit flow), imb_med (3-day flow persistence),
    avg_trade_size (institutional size intensity), amihud (illiquidity short tilt)
  * dropped/trimmed unstable legs: imb_fast (sign flips by year), size_ratio
  * weekly score smoothing (hysteresis in score space) -> membership churn down
Research knobs come from configuration with defaults so the final lane keeps 5 params.
"""

import math

import numpy as np
import pandas as pd
from t62sdk import Book, Position, drawdown_risk_scale

LOOKBACK_H = 1150  # hours per decision (~48 days)


def _tsum(x, w, minp):
    seg = x[-w:]
    good = np.isfinite(seg)
    cnt = good.sum(axis=0)
    tot = np.where(good, seg, 0.0).sum(axis=0)
    return np.where(cnt >= minp, tot, np.nan)


def _tmean(x, w, minp):
    seg = x[-w:]
    good = np.isfinite(seg)
    cnt = good.sum(axis=0)
    tot = np.where(good, seg, 0.0).sum(axis=0)
    return np.where(cnt >= minp, tot / np.maximum(cnt, 1), np.nan)


def _tstd(x, w, minp):
    seg = x[-w:]
    good = np.isfinite(seg)
    cnt = good.sum(axis=0)
    xf = np.where(good, seg, 0.0)
    s = xf.sum(0)
    ss = (xf * xf).sum(0)
    n = np.maximum(cnt, 1).astype(float)
    var = (ss - s * s / n) / np.maximum(n - 1, 1)
    return np.where(cnt >= minp, np.sqrt(np.maximum(var, 0.0)), np.nan)


def _ewm_last(x, halflife):
    a = math.exp(math.log(0.5) / halflife)
    acc = np.full(x.shape[1], np.nan)
    for t in range(x.shape[0]):
        v = x[t]
        good = np.isfinite(v)
        started = np.isfinite(acc)
        acc = np.where(good & started, acc * a + v * (1 - a),
                       np.where(good, v, acc))
    return acc


_W = {"vol": 1.0, "beta": 0.4, "resid": 0.4, "fund": 0.6, "imb": 0.9,
      "imbmed": 0.0, "imbfast": 0.3, "vwap": 0.4, "dev24": 0.3,
      "size": 0.25, "range": 0.0, "maxret": 0.0, "impact": 0.0,
      "bigsize": 0.0, "amihud": -0.2}
_SMOOTH = 0.30  # weight on last week's (blended) score


def _z(a):
    a = np.asarray(a, float)
    med = np.nanmedian(a)
    d = np.nanmedian(np.abs(a - med))
    if not np.isfinite(d) or d <= 0:
        d = np.nanstd(a) * 1.4826
    if not np.isfinite(d) or d <= 0:
        return np.zeros_like(a)
    return np.clip((a - med) / d, -3, 3)


def compute_parts(close, qv, vol, tbq, trades, high, low, f28, btc_close, W=None):
    W = W or _W
    c = np.where(np.isfinite(close) & (close > 0), close, np.nan)
    q = np.where(np.isfinite(qv) & (qv > 0), qv, np.nan)
    v = np.where(np.isfinite(vol) & (vol > 0), vol, np.nan)
    hi = np.where(np.isfinite(high) & (high > 0), high, np.nan)
    lo = np.where(np.isfinite(low) & (low > 0), low, np.nan)
    P = {}
    with np.errstate(all="ignore"):
        lc = np.log(c)
        r = np.diff(lc, axis=0)
        b = np.log(np.where(np.isfinite(btc_close) & (btc_close > 0), btc_close, np.nan))
        rb = np.diff(b, axis=0)

        imb = np.clip(2.0 * (tbq[1:] / q[1:]) - 1.0, -1, 1)
        imb = np.where(np.isfinite(imb), imb, np.nan)
        P["imb_slow"] = _ewm_last(imb, 168)
        P["imb_med"] = _ewm_last(imb, 48)
        P["imb_fast"] = _ewm_last(imb, 12)

        w = 480
        rr = r[-w:]
        bb = rb[-w:]
        good = np.isfinite(rr) & np.isfinite(bb)[:, None]
        n = good.sum(axis=0)
        x = np.where(good, rr, 0.0)
        y = np.where(good, bb[:, None], 0.0)
        nn = np.maximum(n, 1).astype(float)
        mx = x.sum(0) / nn
        my = y.sum(0) / nn
        cov = (x * y).sum(0) / nn - mx * my
        varb = (y * y).sum(0) / nn - my * my
        beta = np.clip(cov / np.maximum(varb, 1e-10), -1.0, 4.0)
        beta = np.where(n >= 200, beta, np.nan)
        P["beta"] = beta

        rs168 = _tsum(np.nan_to_num(r), 168, 60)
        bs168 = np.full(rs168.shape, float(np.nan_to_num(rb[-168:]).sum()))
        P["resid"] = rs168 - beta * bs168
        P["ret168"] = rs168

        cs24 = _tsum(np.nan_to_num(q), 24, 12)
        vs24 = _tsum(np.nan_to_num(v), 24, 12)
        vwap = cs24 / np.where(vs24 > 0, vs24, np.nan)
        P["vwap_dev"] = lc[-1] - np.log(vwap)
        P["dev24"] = lc[-1] - _tmean(np.nan_to_num(lc), 24, 12)

        s168 = _tsum(np.nan_to_num(q), 168, 60)
        t168 = _tsum(np.nan_to_num(trades), 168, 60)
        s48 = _tsum(np.nan_to_num(q), 48, 24)
        t48 = _tsum(np.nan_to_num(trades), 48, 24)
        ats168 = s168 / np.where(t168 > 0, t168, np.nan)
        ats48 = s48 / np.where(t48 > 0, t48, np.nan)
        P["size_ratio"] = np.log(ats48 / np.where(ats168 > 0, ats168, np.nan))
        P["bigsize"] = np.log(ats168)

        vol_d = _tstd(r, 720, 120) * math.sqrt(24)
        P["vol_d"] = vol_d

        dd = np.nan_to_num(r[:(len(r) // 24) * 24].reshape(-1, 24, r.shape[1]).sum(1))[-30:]
        P["maxret"] = np.nanmax(dd, axis=0)

        gi = np.isfinite(r) & np.isfinite(imb)
        ni = np.maximum(gi.sum(0).astype(float), 1)
        bi = np.where(gi, imb, 0).sum(0) / ni
        ri = np.where(gi, r, 0).sum(0) / ni
        cbi = np.where(gi, imb * r, 0).sum(0) / ni - bi * ri
        vbi = np.where(gi, imb * imb, 0).sum(0) / ni - bi * bi
        P["impact"] = np.where(ni >= 300, cbi / np.maximum(vbi, 1e-9), np.nan)

        rng = np.nanmean((hi[-168:] - lo[-168:]) / np.where(c[-168:] > 0, c[-168:], np.nan), axis=0)
        P["range_eff"] = np.where(np.isfinite(rng) & (rng > 0), rng, np.nan)

        ah = _tmean(np.abs(r) / q[1:], 720, 200)
        P["amihud"] = np.log(np.where(np.isfinite(ah) & (ah > 0), ah, np.nan) * 1e9)

        P["fund"] = np.asarray(f28, float)

    # sign convention: score = sum w_i * z_i, so feed (feature, weight) pairs
    pairs = [(-P["vol_d"], W["vol"]), (-P["beta"], W["beta"]), (-P["resid"], W["resid"]),
             (-P["fund"], W["fund"]), (P["imb_slow"], W["imb"]),
             (P["imb_med"], W["imbmed"]), (-P["imb_fast"], W["imbfast"]),
             (-P["vwap_dev"], W["vwap"]), (-P["dev24"], W["dev24"]),
             (P["size_ratio"], W["size"]),
             (P["range_eff"], W["range"]), (P["maxret"], W["maxret"]),
             (P["impact"], W["impact"]), (P["bigsize"], W["bigsize"]),
             (P["amihud"], W["amihud"])]
    score = np.zeros(close.shape[1])
    for a, wt in pairs:
        if wt == 0.0:
            continue
        score = score + np.nan_to_num(_z(a), nan=0.0) * wt
    enough = np.isfinite(c[-168:]).sum(axis=0) >= 96
    score = np.where(enough & np.isfinite(P["vol_d"]) & (P["vol_d"] > 0), score, np.nan)
    return score, P["vol_d"]


def compute_scores(close, qv, vol, tbq, trades, f28, btc_close, high=None, low=None, W=None):
    hi = close if high is None else high
    lo = close if low is None else low
    return compute_parts(close, qv, vol, tbq, trades, hi, lo, f28, btc_close, W)[:2]


def _funding_arr(fund_tbl, days, names):
    pos = {s: i for i, s in enumerate(names)}
    tot = np.zeros(len(names))
    cnt = np.zeros(len(names))
    if fund_tbl is not None and len(fund_tbl):
        syms = [str(s) for s in fund_tbl["symbol"]]
        rts = np.asarray(fund_tbl["rate"], float)
        for s, rt in zip(syms, rts):
            i = pos.get(s)
            if i is not None and np.isfinite(rt):
                tot[i] += rt
                cnt[i] += 1
    with np.errstate(invalid="ignore", divide="ignore"):
        ann = np.where(cnt > 0, tot / np.maximum(cnt, 1) * (365.0 / days), np.nan)
    return ann


def build_strategy(configuration):
    per_side = int(configuration["per_side"])
    target_vol = float(configuration["target_vol"])
    band = float(configuration["deadband"])
    stop_mult = float(configuration["stop_mult"])
    gross_cap = float(configuration.get("gross_cap", 0.85))
    smooth = float(configuration.get("smooth", _SMOOTH))
    wg = dict(_W)
    for k, v in (configuration.get("wg") or {}).items():
        wg[k] = float(v)

    class Strategy:
        def decide(self, ctx):
            try:
                return self._decide(ctx)
            except Exception:
                try:
                    return self._fallback(ctx)
                except Exception:
                    return Book(())

        def _fallback(self, ctx):
            uni = {str(m.symbol) for m in ctx.universe}
            keep = getattr(self, "last_w", None) or {}
            pos = []
            for s, w in keep.items():
                if s in uni and abs(w) > 0.004:
                    pos.append(Position(s, float(np.sign(w) * min(abs(w), 0.14)), 0.12))
            g = sum(abs(p.weight) for p in pos)
            if g > 0.97 and g > 0:
                pos = [Position(p.symbol, p.weight * 0.97 / g, p.stop) for p in pos]
            if len(pos) < 4:
                return Book(())
            return Book(tuple(pos))

        def _decide(self, ctx):
            acct = ctx.account
            if acct is not None and getattr(acct, "halted", False):
                return Book(())
            names = [str(m.symbol) for m in ctx.universe]
            if len(names) < 8:
                return Book(())
            close = ctx.bars("close", hours=LOOKBACK_H).to_numpy(np.float64)
            qv = ctx.bars("quote_volume", hours=LOOKBACK_H).to_numpy(np.float64)
            vol = ctx.bars("volume", hours=LOOKBACK_H).to_numpy(np.float64)
            tbq = ctx.bars("taker_buy_quote_volume", hours=LOOKBACK_H).to_numpy(np.float64)
            trd = ctx.bars("trades", hours=LOOKBACK_H).to_numpy(np.float64)
            hi = ctx.bars("high", hours=LOOKBACK_H).to_numpy(np.float64)
            lo = ctx.bars("low", hours=LOOKBACK_H).to_numpy(np.float64)
            btc = ctx.benchmark("BTC", "close", hours=LOOKBACK_H).to_numpy(np.float64)
            try:
                f28 = _funding_arr(ctx.funding(days=28, symbols=names), 28, names)
            except Exception:
                f28 = np.full(len(names), np.nan)
            score, vol_d = compute_parts(close, qv, vol, tbq, trd, hi, lo, f28, btc, W=wg)

            # weekly score smoothing (per-symbol, new names start raw)
            prev = getattr(self, "prev_score", None) or {}
            if smooth > 0:
                zraw = _z(score)
                blended = np.array([
                    (1 - smooth) * zraw[i] + smooth * prev.get(s, zraw[i])
                    for i, s in enumerate(names)])
                score = blended
            self.prev_score = dict(zip(names, _z(score)))

            # delisting-notice guard: never long a coin already announced for
            # removal but not yet settled (its terminal crash would hit longs)
            try:
                nd = ctx.notices()
                if len(nd):
                    now = pd.Timestamp(ctx.decision_time)
                    risky = set()
                    for row in nd.itertuples():
                        if str(row.kind) != "delist":
                            continue
                        ann = pd.Timestamp(row.announced_at)
                        stl = pd.Timestamp(row.settlement_at)
                        if ann < now < stl:
                            risky.add(str(row.symbol))
                    for i, s in enumerate(names):
                        if s in risky and np.isfinite(score[i]):
                            score[i] = -1e9  # short-eligible only
            except Exception:
                pass

            ok = np.isfinite(score) & np.isfinite(vol_d) & (vol_d > 0.004) & (vol_d < 0.6)
            idx = np.flatnonzero(ok)
            if len(idx) < 8:
                return self._fallback(ctx)
            ps = min(per_side, max(3, len(idx) // 2 - 1))
            order = idx[np.argsort(score[idx], kind="stable")]
            longs = order[-ps:]
            shorts = order[:ps]

            def side_w(ix):
                w = 1.0 / vol_d[ix]
                w = np.minimum(w, 2.5 * np.median(w))
                return w / w.sum()

            wl, ws = side_w(longs), side_w(shorts)
            unit = np.zeros(len(names))
            unit[longs] = wl * 0.5
            unit[shorts] = -ws * 0.5
            cap = 0.20 * np.abs(unit).sum()
            big = np.abs(unit) > cap
            if big.any():
                unit[big] = np.sign(unit[big]) * cap

            lc2 = np.log(np.where(np.isfinite(close) & (close > 0), close, np.nan))
            rr2 = np.nan_to_num(np.diff(lc2, axis=0))[-504:]
            rc = rr2 @ unit
            sd = math.sqrt(24 * 365)
            v_long = rc.std(ddof=1) * sd if len(rc) > 24 else 0.3
            v_short = rc[-168:].std(ddof=1) * sd if len(rc) >= 168 else v_long
            v = max(v_long, v_short)
            if not np.isfinite(v) or v <= 1e-6:
                v = 0.30
            v = min(v, 0.42)
            scale = min(1.0, target_vol / v)
            if acct is not None:
                scale *= max(0.4, drawdown_risk_scale(acct))
            target = unit * min(gross_cap, max(0.35 * gross_cap, scale))

            cur = {}
            if acct is not None:
                for p in acct.positions:
                    cur[str(p.symbol)] = float(getattr(p, "weight", 0.0))
            avg_w = max(float(np.abs(target[target != 0]).mean()), 0.004)
            band_size = band * avg_w
            final = np.zeros(len(names))
            for i, s in enumerate(names):
                tw = float(target[i])
                cw = float(cur.get(s, 0.0))
                if abs(tw - cw) <= band_size:
                    w = cw if abs(cw) > 0.0015 or tw == 0.0 else tw
                else:
                    w = tw
                if tw * w < 0:
                    w = tw
                final[i] = w
            lg = final[final > 0].sum()
            sg = -final[final < 0].sum()
            if lg <= 1e-9 or sg <= 1e-9:
                final = target.copy()
                lg = final[final > 0].sum()
                sg = -final[final < 0].sum()
            m = min(lg, sg)
            final[final > 0] *= m / lg
            final[final < 0] *= m / sg
            g = np.abs(final).sum()
            if g > 0.98:
                final *= 0.98 / g
            final[np.abs(final) < 0.0015] = 0.0
            final = np.clip(final, -0.14, 0.14)
            if np.abs(final).sum() < 0.06 or (final > 0).sum() < 3 or (final < 0).sum() < 3:
                final = np.clip(target, -0.14, 0.14)

            stops = np.clip(stop_mult * vol_d * math.sqrt(7), 0.05, 0.16)
            pos = []
            for i, w in enumerate(final):
                if not np.isfinite(w) or abs(w) < 0.0015:
                    continue
                st = float(stops[i]) if np.isfinite(stops[i]) else 0.12
                pos.append(Position(names[i], float(np.clip(w, -0.14, 0.14)),
                                    min(max(st, 0.03), 0.18)))
            if sum(abs(p.weight) for p in pos) > 0.995 or len(pos) > 40:
                raise RuntimeError("book exceeds limits")
            self.last_w = {p.symbol: p.weight for p in pos}
            return Book(tuple(pos))

    return Strategy()
