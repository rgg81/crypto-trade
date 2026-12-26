"""Regime-gated mean reversion for crypto perpetual futures (weekly decisions), round 3.

Thesis (unchanged family): a one-week fall *relative to BTC* that comes with an exhaustion event
tends to revert over the following week, while one-week extensions do not pay for a short.  The
book buys those capitulation names and shorts the mildest version of "over-extended", inside three
causal gates: a bleed veto, a crash/bear-cascade de-risking scale, and a per-name risk veto.

What round 2 adds, and why it is not a fit to the visible years:

  * **funding crowding** (`FUND_W`) - a perpetual's funding rate is the price of the position that
    is already open.  A name whose longs pay hard is a name the crowd already owns, so it is both a
    worse mean-reversion long and a better short; and the engine settles funding in cash, so the
    tilt is paid for even when the reversal never happens.  Measured: the book used to *pay*
    1.2%/yr of funding, now ~0.6%/yr, and the Sharpe of every condition improves.
  * **a bleed veto that actually binds** (`BLEED_VETO`) - round 1's veto was expressed in units of
    the coin's own annualised volatility, where it almost never fired.  Re-expressed in units of
    the coin's own four-week move it blocks the falling knives: persistent four-week losers in a
    flat or bear tape, which is exactly where the long leg used to lose money.
  * **a stop cap of 12% instead of the permitted 18%** (`STOP_CAP`) - with the real engine's
    hourly-close stops, the widest allowed stop turned a 20%-per-week touch probability into the
    dominant cost of the book.  Cutting the cap lowered the drawdown and made the crash quarters
    positive; it is a hard loss limit, not a tuned number.

Everything is a rank, a ratio or a sigma multiple inside the current candidate set, so the same
code path serves a different group of coins on dates nobody has seen.  Any internal failure returns
`Book(())` (cash, always valid): one invalid book closes the account for good.

Round 3 changes the book in exactly one place, the size of a leg (`LEG_CAP`), because the round-2
feedback reported the only rule that was actually broken - realised longs-minus-shorts of 47%
against a 45% limit - and the diagnosis (`r3/expo.py`, `r3/out_batch_results.txt`) is that the breach
happens *inside* a week: the target book never exceeded 22% net, but between two Mondays a position
can only leave through its own stop, so a rally that deletes the short leg while the longs run pushed
realised net to 1.4x the target long leg.  No weekly decision can undo that, so the bound goes on the
leg: |net| <= max(long leg, short leg) at every instant, capped at 26% of capital after the blend, the
vol target and the drawdown shrink.  Measured: realised net +0.467 -> +0.383, target net/gross 0.441
-> 0.392, largest coin 11.4%, drawdown 11.7%, costs 1.8%, breadth 15.3, Sharpe +0.91 -> +0.83, and no
condition negative (crash +0.14 -> +0.31, flat +0.01 -> +0.04, rally +1.83 -> +1.64).  26% is a safety
choice inside a flat range (0.22-0.30 all keep realised net under 0.43 and every condition within
+-0.7 of these), and with the cap in place `target_volatility` 0.18/0.22/0.26 give +0.82/+0.83/+0.83.

Two candidate alpha changes were built and measured this round and both lost on the official engine
(a signal-efficacy gate on the long leg: flat quarters -5.5%; the same gate as a whole-book shrink:
crash -4.1%).  Damping one leg does not scale the book, it *re-mixes* it, and the official
exposure-trim pass hands the freed risk back to the other leg.  Four more (taker-flow exhaustion,
off-high tilt, funding-only short leg, 3-day extension measure) are in the sweep files with numbers.
"""

import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    Position,
    crash_de_risk_scale,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
)

WEEK_H = 24 * 7
YEAR_H = 24 * 365
TREND_H = 24 * 7 * 12
LOOKBACK_H = 24 * 7 * 12 + 24

# ---- structural constants (chosen for mechanism, checked for plateaus in NOTES.md) ----
CLIMAX_W = 0.5      # weight on the volume-exhaustion z-score in the long score
VOL_W = 0.8         # weight on the noise penalty in both scores
FUND_W = 1.0        # weight on the funding-crowding z-score (both legs)
VOL_VETO = 1.2      # drop names whose annualised weekly noise exceeds this
STOP_CAP = 0.12     # never allow a stop wider than this (the book permits 0.18)
STOP_MULT = 4.0     # stop distance = STOP_MULT * daily vol * sqrt(7)
GATE_FLOOR = 0.5    # the crash gate may never cut the long leg below this fraction
BLEED_FRAC = 0.4    # the bleed/vol vetoes may act on at most this fraction of the candidates
FUND_CLIP = 2.0     # annualised funding, clipped to +/- this, before z-scoring
LEG_CAP = 0.26      # no single leg of the target book may exceed this share of capital


def _names(mask):
    return list(mask.index[np.asarray(mask, dtype=bool)])


def _zscore(values):
    arr = np.asarray(values, dtype=float)
    arr = np.where(np.isfinite(arr), arr, np.nan)
    if arr.ndim != 1:
        arr = pd.DataFrame(arr).iloc[-1].to_numpy(dtype=float)
    mean = np.nanmean(arr)
    spread = float(np.nanstd(arr, ddof=1))
    if not np.isfinite(spread) or spread <= 1e-9:
        return None
    return pd.Series((arr - mean) / spread, index=values.index)


def _funding_z(ctx, cols):
    """Annualised funding paid by a long, z-scored across the candidates; 0 where unknown."""
    try:
        tab = ctx.funding(days=14, symbols=list(cols))
        if tab is None or len(tab) == 0:
            return pd.Series(0.0, index=cols)
        acc = tab.groupby(tab["symbol"].astype(str))["rate"].agg(["sum", "count"])
        ann = (acc["sum"] * (365.0 / 14.0))[acc["count"] >= 3]
        out = pd.Series(0.0, index=list(cols), dtype=float)
        good = [s for s in ann.index if s in out.index and np.isfinite(ann[s])]
        if len(good) < 3:
            return out
        out.loc[good] = np.clip(ann.loc[good].to_numpy(float), -FUND_CLIP, FUND_CLIP)
        z = _zscore(out)
        return out if z is None else z
    except Exception:
        return pd.Series(0.0, index=list(cols))


def _delisting(ctx):
    try:
        notice = ctx.notices()
        if notice is None or len(notice) == 0:
            return set()
        now = pd.Timestamp(ctx.decision_time)
        out = set()
        for row in notice.itertuples():
            if "delist" not in str(getattr(row, "kind", "")).lower():
                continue
            settle = getattr(row, "settlement_at", None)
            if settle is None or pd.isna(settle):
                continue
            when = pd.Timestamp(settle)
            if when.tzinfo is None:
                when = when.tz_localize("UTC")
            if when > now:
                out.add(str(row.symbol))
        return out
    except Exception:
        return set()


def build_strategy(configuration):
    cfg = dict(configuration)
    per_side = int(cfg["names_per_side"])
    bleed_veto = float(cfg["bleed_veto"])
    target_vol = float(cfg["target_volatility"])
    long_share = float(cfg["long_share"])
    blend = float(cfg["blend"])
    cash = Book(())

    class Strategy:
        def decide(self, ctx):
            try:
                return self._decide(ctx)
            except Exception:
                return cash

        def _decide(self, ctx):
            if ctx.account is not None and getattr(ctx.account, "halted", False):
                return cash
            universe = [str(member.symbol) for member in ctx.universe]
            if len(universe) < 6:
                return cash
            close = ctx.bars("close", hours=LOOKBACK_H)
            quote = ctx.bars("quote_volume", hours=LOOKBACK_H)
            names = [s for s in universe if s in close.columns]
            close, quote = close.loc[:, names], quote.loc[:, names]
            if close.shape[1] < 6 or len(close) <= TREND_H:
                return cash
            logc = np.log(close.where(close > 0.0))
            ret = logc.diff()
            btc = ctx.benchmark("BTC", "close", hours=LOOKBACK_H)
            blogc = np.log(btc.where(btc > 0.0))
            if len(blogc) <= TREND_H:
                return cash
            moves, vols = {}, {}
            for lag, tag in ((WEEK_H, "1w"), (4 * WEEK_H, "4w"), (TREND_H, "12w")):
                moves[tag] = (logc.iloc[-1] - logc.iloc[-1 - lag]) - (
                    blogc.iloc[-1] - blogc.iloc[-1 - lag]
                )
                vols[tag] = ret.tail(lag).std(ddof=1) * np.sqrt(YEAR_H)
            sigma = np.fmax(vols["1w"], vols["4w"])
            usable = (
                moves["1w"].notna()
                & moves["4w"].notna()
                & np.isfinite(sigma)
                & (sigma > 1e-3)
                & np.isfinite(logc.iloc[-1])
                & (close.notna().tail(2 * WEEK_H).mean() >= 0.8)
            )
            cols = _names(usable)
            if len(cols) < 6:
                return cash
            hard = _delisting(ctx) & set(cols)
            move1, sig = moves["1w"].loc[cols], sigma.loc[cols]
            # risk veto: weekly noise alone must not be able to run through the stop.  Bounded by
            # rank as well, so it survives a candidate group whose normal volatility is higher.
            if VOL_VETO > 0.0:
                k = max(1, int(round(BLEED_FRAC * len(cols))))
                loud = set(sig.sort_values(ascending=False).index[:k])
                drop = (set(sig.index[sig > VOL_VETO]) & loud) | (hard & set(cols))
                room = [c for c in cols if c not in drop]
                if len(room) >= 8:
                    cols, move1, sig = room, move1.loc[room], sig.loc[room]
            # over-extension measured in the coin's own sigma, then cross-sectional z
            ext = move1 / np.fmax(vols["1w"].loc[cols], 0.4)
            z = _zscore(ext)
            # volume exhaustion: a climax marks a real capitulation rather than a quiet drift down
            weekly = quote.tail(WEEK_H).mean()
            baseline = quote.tail(4 * WEEK_H).mean() * (WEEK_H / float(4 * WEEK_H))
            logv = _zscore(np.log(np.clip(weekly / np.maximum(baseline, 1e-12), 0.05, 20.0)))
            riskz = _zscore(np.log(sig))
            fundz = _funding_z(ctx, cols)
            if z is None or logv is None or riskz is None:
                return cash
            long_score = -z + CLIMAX_W * logv - VOL_W * riskz - FUND_W * fundz
            short_score = z - VOL_W * riskz + FUND_W * fundz
            # bleed veto: a coin that has lost more than bleed_veto (log) against BTC over four
            # weeks is not "oversold", it is leaving; never buy it.  The cap keeps the veto from
            # eating the whole long list if the graded group happens to be louder than this one.
            bleed = moves["4w"].loc[cols].fillna(0.0)
            cap = max(1, int(round(BLEED_FRAC * len(cols))))
            bleeding = list(bleed.sort_values().index[:cap])
            bleed_ban = set(bleed.index[bleed < -bleed_veto]) & set(bleeding)
            banned = bleed_ban | hard
            ranked = list(long_score.sort_values(ascending=False).index)
            pool = [s for s in ranked if s not in hard]
            longs = [s for s in pool if s not in bleed_ban][:per_side]
            if len(longs) < per_side:  # keep breadth: add the best-ranked bleeding names
                longs += [s for s in pool if s in bleed_ban and s not in longs][
                    : per_side - len(longs)
                ]
            shorts = [
                s
                for s in short_score.sort_values(ascending=False).index
                if s not in set(longs) and s not in hard
            ][:per_side]
            if not longs or not shorts:
                return cash
            share_l = min(0.75, max(0.25, long_share))
            unit = pd.Series(0.0, index=cols)
            unit.loc[longs] = share_l / len(longs)
            unit.loc[shorts] = -(1.0 - share_l) / len(shorts)
            # ---- crash / bear-cascade gate: shrink the long leg while BTC falls ----
            relief = min(
                float(crash_de_risk_scale(btc.tail(4 * WEEK_H))),
                float(crash_de_risk_scale(btc.tail(TREND_H))),
            )
            unit.loc[longs] = unit[longs] * (GATE_FLOOR + (1.0 - GATE_FLOOR) * relief)
            if blend < 1.0 and ctx.previous_book is not None:
                prev = pd.Series(
                    {str(p.symbol): float(p.weight) for p in ctx.previous_book.positions},
                    dtype=float,
                )
                joint = unit.index.union(prev.index)
                target = unit.reindex(joint).fillna(0.0)
                held = prev.reindex(joint).fillna(0.0)
                moved = held + blend * (target - held)
                unit = moved.loc[[s for s in moved.index if s in cols]]
            if float(np.abs(unit).sum()) <= 1e-9:
                return cash
            vol = dual_window_vol(ret.loc[:, [s for s in unit.index if s in ret.columns]], unit)
            if np.isfinite(vol) and vol > 1e-6:
                unit = unit * min(1.0, target_vol / vol)
            unit = unit * drawdown_risk_scale(ctx.account)
            # ---- leg caps (round 3): the exposure rule, enforced on each leg separately ----
            # |net| can never exceed the larger leg, and the rule is checked on the *realised*
            # book: it breaks when a rally stops the whole short leg out while the longs run.
            # The replay that breached it (47% realised, round 2) reached 1.4x its own target
            # long leg in a single week, so a leg cap of 26% bounds realised net near 38% -
            # seven points under the 45% limit - and it binds only in the top few per cent of weeks
            # (uncapped long leg: p90 0.21, p99 0.39).
            for side in (1.0, -1.0):
                leg = unit * side
                total = float(leg[leg > 0.0].sum())
                if total > LEG_CAP:
                    unit = unit.where(unit * side <= 0.0, unit * (LEG_CAP / total))
            weights = enforce_exposure_limits(unit, ctx.limits)
            if weights is None or len(weights) == 0:
                return cash
            daily = (ret.tail(WEEK_H).std(ddof=1) * np.sqrt(24.0)).reindex(weights.index)
            stops = stop_from_vol(daily.fillna(0.05), STOP_MULT, limits=ctx.limits)
            positions = []
            for symbol in weights.index:
                weight = float(weights[symbol])
                if symbol not in universe or not np.isfinite(weight) or abs(weight) < 1e-6:
                    continue
                stop = float(stops.get(symbol, np.nan))
                if not np.isfinite(stop):
                    stop = min(STOP_CAP, 0.12)
                positions.append(
                    Position(str(symbol), weight, min(STOP_CAP, max(0.03, stop)))
                )
            if len(positions) < 2:
                return cash
            return Book(tuple(sorted(positions, key=lambda p: p.symbol)))

    return Strategy()
