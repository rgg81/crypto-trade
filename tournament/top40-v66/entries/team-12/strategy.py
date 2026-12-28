"""free_choice round 3: "how much forced order is left in a coin".

Mechanism -- who has to trade, why, and who pays
------------------------------------------------
Every Monday the venue republishes the 40 most traded coins and fills at 03:00. Any book that may
only hold the list has to hold exactly this list, and has to re-create it at every fill. The rule
therefore prints a dated, non-optional order for every coin in the list, and what a trader can own
is the residual of that order, not a forecast of a price:

  * A coin that has held its place for many consecutive weeks has no order left to make. Its
    holders cannot be shaken out by price and are not allowed to sell it, so anyone else who wants
    the coin has to buy it from them. The base is captive and durable -> long.

  * A coin that got in because its traded volume multiplied has just been bought once, by the whole
    captive base, in one fill, at the most expensive print of its list life, with a crowd behind
    it. That order is finished: it will not repeat, and on the day the volume fades the same base
    has to close it. The buying is already paid for -> short.

So the score is the list's own history: consecutive weeks on the list, minus the volume trend that
carried the coin into it, measured with the number the rule itself publishes over `win` weeks.
Nothing else enters: no price level, no coin name, no funding, no open interest, no clock, no size
in dollars. Everything is relative to the list, so it transfers to coins nobody has shown us.

Round 2 shipped durability alone and scored +0.08. The tilt was there (+1.2 weekly unique sharpe
without stops) and the book leaked it. The leak was measured, not guessed (study/g3..g6, sweepH..J):

  * the round-2 hysteresis "margin" was inert -- its keep-branch can never fire -- and every real
    buffer tested made the book worse (unique +0.82 -> +0.57 at a 40% buffer): part of the tilt
    lives in the week the run breaks. No buffer.
  * stops: 18% on both sides. Tight long stops (1.6x weekly vol) fire on ~40% of position-weeks and
    realise a loss on the calm leg for nothing; they added volatility, not protection.
  * the kit shrinker (`drawdown_risk_scale`: 0.2 at a 9% drawdown) sells every recovery. The account
    is closed for good at 15%, so the protection has to be real but shallow: nothing until `dd0`,
    then a linear shrink to a floor of 0.35. Measured: same Sharpe, drawdown 0.091 -> 0.079.
  * the vol forecast is the book's own hourly history at unit weights, and the scale is capped at
    1.0, so a quiet week cannot lever the gross past the rules.
  * each leg is clipped to half of what the venue can fill (0.1% of 24-hour turnover) and the two
    legs are rebalanced to the smaller one, so hidden (smaller, thinner) coins get a balanced book
    instead of an accidental net-long one -- a net-long book is the market factor and worth nothing.
"""
import numpy as np
import pandas as pd
from t62sdk import Book, Position, enforce_exposure_limits


def build_strategy(configuration):
    cfg = configuration
    ps = int(cfg.get("per_side", 10))            # names per side (>= 12 effective positions)
    target = float(cfg.get("target", 0.042))     # yearly volatility of the book
    q = float(cfg.get("trend", 0.30))            # weight of the order-that-brought-it-in term
    win = int(cfg.get("win", 20))                # weeks that trend is measured over
    dd0 = float(cfg.get("dd0", 0.045))           # drawdown protection starts here
    dslope, dfloor = 8.0, 0.35                   # ... shrinks this fast, never below this
    hist_weeks = win + 6

    class Strategy:
        def decide(self, ctx):
            try:
                if ctx.account.halted:
                    return Book(())
                names = [m.symbol for m in ctx.universe]
                # a thin hidden list must still get a book: 7 a side is the smallest set that can
                # hold the 12-position breadth floor.
                k = min(ps, (len(names) - 4) // 2)
                if len(names) < 18 or k < 7:
                    return Book(())
                mv_now = {m.symbol: float(m.median_quote_volume) for m in ctx.universe}
                mv_now = {s: (v if v == v and v > 0 else np.nan) for s, v in mv_now.items()}

                # ---- the published list, week by week ----
                h = ctx.membership_history(weeks=hist_weeks)
                h = h[["week", "symbol", "median_quote_volume"]].dropna()
                h["week"] = pd.to_datetime(h["week"], utc=True)
                present, mvs = {}, {}
                for w, s, v in h.itertuples(index=False, name=None):
                    present.setdefault(w, set()).add(s)
                    v = float(v)
                    mvs[(w, s)] = v if v == v and v > 0 else np.nan
                weeks = sorted(present)
                now = ctx.decision_time
                if now not in present:
                    return Book(())
                i0 = weeks.index(now)
                if i0 < 4:
                    return Book(())
                ref = weeks[i0 - win] if i0 >= win else None

                raw = {}
                for s in names:
                    run, i = 0, i0
                    while i >= 0 and s in present[weeks[i]]:      # the durable base
                        run += 1
                        i -= 1
                    tr = 0.0                                      # no history: no trend claim
                    if ref is not None:
                        v, v0 = mv_now.get(s, np.nan), mvs.get((ref, s), np.nan)
                        if v == v and v0 == v0:
                            tr = float(np.clip(np.log(v / v0), -1.5, 1.5))
                    raw[s] = np.log(max(run, 1)) - q * tr
                sc = pd.Series([raw[s] for s in names], index=names, dtype=float)
                sd = float(sc.std(ddof=0))
                if not np.isfinite(sd) or sd <= 1e-12:
                    return Book(())
                sc = (sc - sc.mean()) / sd

                order = sc.sort_values(kind="mergesort")
                longs = list(order.index[-k:])        # held by a base that cannot move
                shorts = list(order.index[:k])        # already bought once

                # ---- size: the quiet names carry more of the tilt ----
                px = ctx.bars("close", hours=24 * 28, symbols=names)
                rets = np.log(px.where(px > 0)).diff()
                daily = (rets.std(ddof=1) * 24 ** 0.5).clip(lower=0.02, upper=0.40).fillna(0.20)
                inv = 1.0 / daily
                pos = inv[longs].astype(float)
                neg = inv[shorts].astype(float)
                if float(pos.sum()) <= 0.0 or float(neg.sum()) <= 0.0:
                    return Book(())
                pos = 0.5 * pos / pos.sum()
                neg = 0.5 * neg / neg.sum()

                # ---- ask only for what can be filled; keep the two legs equal ----
                try:
                    adv = ctx.bars("quote_volume", hours=24, symbols=names).sum()
                    eq = max(float(ctx.account.equity), 1.0)
                    lim = {}
                    for s in list(pos.index) + list(neg.index):
                        a = float(adv.get(s, np.nan))
                        w = float(pos.get(s, neg.get(s)))
                        lim[s] = min(w, 0.5 * 0.001 * a / eq) if a == a and a > 0 else w
                    pos = pd.Series({s: lim[s] for s in pos.index})
                    neg = pd.Series({s: lim[s] for s in neg.index})
                    gp, gn = float(pos.sum()), float(neg.sum())
                    if gp <= 1e-9 or gn <= 1e-9:
                        return Book(())
                    g = min(gp, gn)
                    pos, neg = pos * (g / gp), neg * (g / gn)
                except Exception:
                    pass
                unit = pd.concat([pos, -neg])
                br = (rets[list(unit.index)].fillna(0.0) * unit.to_numpy()).sum(axis=1)
                vol_est = float(br.std(ddof=1) * (24 * 365) ** 0.5)
                if not np.isfinite(vol_est) or vol_est <= 1e-6:
                    return Book(())
                scale = min(1.0, target / vol_est)
                dd = float(getattr(ctx.account, "maximum_drawdown", 0.0) or 0.0)
                if dd > dd0:
                    scale *= max(dfloor, 1.0 - dslope * (dd - dd0))
                weights = enforce_exposure_limits(unit * scale, ctx.limits)
                wmax = float(getattr(ctx.limits, "max_stop", 0.18) or 0.18)
                book = tuple(Position(c, float(w), wmax)
                             for c, w in sorted(weights.items()) if abs(w) > 1e-6)
                return Book(book) if book else Book(())
            except Exception:
                return Book(())

    return Strategy()
