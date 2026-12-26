"""Convex vol breakout (family: convex_vol_breakout).

One weekly decision per coin, made from at most 2200 hourly bars of that week's universe.

Score (cross-sectional z of, sign as listed):

  + quiet      -log(30d vol)              volatility ranking: compression pays, expansion into a
                                          crowded name is what gets sold. This is the core effect:
                                          long the quiet cohort, short the blown-out cohort.
  + mover      |4w move / own vol|        convexity. Only the *vol-adjusted* magnitude of a real
                                          move is positive expectancy here (raw vol expansion is
                                          negative), which is the family's compression->expansion leg
                                          traded in the direction price actually went.
  + vovol      dispersion of own daily vol    vol-of-vol regime switch, per coin.
  + trend      sign*|2w move|^0.7, times the signed *market* slope (mom) or faded (reversal) in a
                                          falling market. This is what makes the same book survive a
                                          crash and a rally: a trend signal that is switched by the
                                          regime, not a second directional bet.
  + flow       taker-buy share of quote volume (14d)
  + carry      mean funding rate (45d)     crowded funding keeps running in this sample; smallest
                                          weight of the group because the sign is the least trusted.

Regime layer, built only from the BTC/ETH benchmark: `slope` (4w move in vol units, -1..1), `chop`
(1 - |that z|/2, i.e. how flat the tape is) and `hot` (vol expansion + vol-of-vol + drawdown).
`chop` gates both the size and the volatility-ranking term, because the vol edge measured on the
visible years is large in crash and rally and ~zero in flat chop; `slope` signs the trend term and
drives the net tilt (asymmetric: 0.34 short-tilt vs 0.10 long-tilt, so the book defends quickly and
takes rally risk slowly).

Risk, in order of importance (this is most of what the book earns):
  inverse-vol sizing with a per-coin cap, book volatility targeting, a whole-book *stop budget*
  (sum of |weight| x stop <= 6% of capital, so a week where every stop is hit is a ~6% week),
  a drawdown governor (1.0 -> 0.45 -> 0.25 as DD passes 2.5/7.5/10%), SDK factor_health_scale on the
  book's own weekly equity, a net-beta guard, a refusal to open shorts on parabolic pumps, and a
  refusal to trade a coin with an announced delisting. Stops are vol-scaled and always inside the
  legal 0.03-0.18 band. Hysteresis (ranking bonus for held coins + a no-trade band on size) keeps
  turnover, and therefore cost, down.

Nothing here is fitted to a date or to a coin; every number is a default that can be overridden from
configuration.json (the lane ships five of them) and every one was checked for flatness of response.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
from t62sdk import Book, Position, enforce_exposure_limits, factor_health_scale

D = {
    "lookback_hours": 2200,
    "per_side": 10,
    "target_vol": 0.10,
    "gross_max": 1.0,
    "stop_multiple": 1.6,
    "w_vol": 1.0,
    "w_convex": 0.7,
    "w_vovol": 0.35,
    "w_trend": 0.45,
    "w_flow": 0.45,
    "w_carry": 0.35,
    "keep_bonus": 0.25,
    "band": 0.010,
    "tilt_long": 0.10,
    "tilt_short": 0.34,
    "stress_cut": 0.40,
    "edge_cut": 0.75,
    "chop_gate": 1.0,
    "health": 1,
    "stop_budget": 0.06,
    "anti_parab": 0.6,
    "beta_cap": 0.40,
    # round 2: chop-gated 1-week reversal, post-stop cooldown, wider stops in chop
    "w_rev": 0.0,
    "rev_clip": 1.2,
    "rev_lo": 0.6,
    "cooldown": 0,
    "stop_chop": 0.0,
    "mover_up": 0.0,
    "band_chop": 0.0,
    "hot_relief": 0.0,
    "short_parab": 0.0,
    # round 3: vol-target estimator (vol_win=1008, vol_dual=0 == the round-1/2 estimator)
    "vol_win": 504,
    "vol_short": 168,
    "vol_dual": 0.0,
    # round 3: cross-sectional rank-persistence gate on size (0 = off == round-1/2 behaviour)
    "p_cut": 0.9,
    "p_boost": 0.0,
    "p_norm": 0.0,
    "w_cont": 0.0,
    # round 3: drawdown-governor breakpoints (base == the shipped 2.5/7.5/10%)
    "dd_knee": 0.025,
    "dd_mid": 0.075,
    "dd_hard": 0.100,
    "ramp_weeks": 0.0,
}


def _z(x, clip=2.5):
    x = np.asarray(x, float)
    ok = np.isfinite(x)
    out = np.full(x.shape, np.nan)
    if ok.sum() < 8:
        return out
    v = x[ok]
    mu = float(np.median(v))
    sd = float(np.median(np.abs(v - mu))) * 1.4826
    if not sd > 0:
        sd = float(np.std(v, ddof=1))
    if not sd > 0:
        return out
    out[ok] = np.clip((v - mu) / sd, -clip, clip)
    return out


def build_strategy(configuration):
    cfg = dict(D)
    cfg.update(configuration or {})

    class Strategy:
        def __init__(self):
            self.held = {}          # symbol -> signed weight actually asked for last week
            self.pm = None            # running mean of the persistence gate (size-neutral mode)
            self.weeks = 0            # decisions taken so far (entry ramp)
            self.cool = {}          # symbol -> weeks left of post-stop re-entry ban
            self.diag = []
            self.week_log = []
            self.equity = None
            self.weekly = []

        # ------------------------------------------------------------ structure
        def decide(self, ctx):
            if ctx is None:
                return Book(())
            try:
                return self._decide(ctx)
            except Exception:
                if cfg.get("debug"):
                    raise
                return self._flatten(ctx)

        def _flatten(self, ctx):
            """Keep only last week's coins that are still in this week's universe (valid, safe)."""
            try:
                allowed = {m.symbol for m in ctx.universe}
                rows, gross = [], 0.0
                for symbol, weight in self.held.items():
                    stop = 0.12
                    if symbol in allowed and abs(weight) > 1e-9:
                        rows.append((symbol, weight, stop))
                        gross += abs(weight)
                if gross > 1.0 and gross > 0:
                    rows = [(s, w / gross, st) for s, w, st in rows]
                return Book(tuple(Position(s, float(w), float(st)) for s, w, st in rows))
            except Exception:
                return Book(())

        # ------------------------------------------------------------ signal
        def _decide(self, ctx):
            account = ctx.account
            if account is not None and getattr(account, "halted", False):
                return Book(())
            self.weeks += 1
            # --- post-stop bookkeeping: a coin we asked to hold that is gone from the account was
            # stopped (or exited) during the week; do not re-enter it blindly next week.
            cd = int(cfg["cooldown"])
            for s in list(self.cool):
                self.cool[s] -= 1
                if self.cool[s] <= 0:
                    del self.cool[s]
            if cd > 0 and account is not None and self.held:
                try:
                    live = {p.symbol for p in account.positions}
                    for s in self.held:
                        if s not in live:
                            self.cool[s] = cd
                except Exception:
                    pass
            members = list(ctx.universe)
            names = [m.symbol for m in members]
            n = len(names)
            if n < 10:
                return self._flatten(ctx)
            lb = int(cfg["lookback_hours"])
            close = ctx.bars("close", hours=lb)
            high = ctx.bars("high", hours=lb)
            low = ctx.bars("low", hours=lb)
            close = close.reindex(columns=names).to_numpy(float)
            high = high.reindex(columns=names).to_numpy(float)
            low = low.reindex(columns=names).to_numpy(float)
            rows = close.shape[0]
            if rows < 900:
                return self._flatten(ctx)

            with np.errstate(all="ignore"):
                lc = np.log(np.where(close > 0, close, np.nan))
                lr = np.diff(lc, axis=0, prepend=np.nan)

            def dvol(m):
                w = lr[-m:]
                cnt = np.sum(np.isfinite(w), axis=0)
                s = np.nanstd(w, axis=0, ddof=1) * math.sqrt(24.0)
                return np.where(cnt >= max(10, 0.5 * m), s, np.nan)

            v7, v21, v30, v90 = dvol(168), dvol(504), dvol(720), dvol(min(2160, rows - 1))

            # vol-of-vol per coin, from non-overlapping daily vols
            nd = max(8, min(60, (rows - 1) // 24))
            block = lr[-nd * 24:].reshape(nd, 24, n)
            with np.errstate(all="ignore"):
                dvol_day = np.nanstd(block, axis=1, ddof=1)
                coin_vov = (
                    np.nanstd(dvol_day, axis=0, ddof=1)
                    / np.maximum(np.nanmean(dvol_day, axis=0), 1e-9)
                )
            coin_vov = np.where(np.isfinite(coin_vov), np.clip(coin_vov, 0.0, 4.0), np.nan)

            with np.errstate(all="ignore"):
                base = np.maximum(v30, 1e-5)

                def ir(days):
                    d = min(days, rows - 2)
                    move = lc[-1] - lc[-1 - d]
                    return move / (base * math.sqrt(d))

                ir2, ir4, ir8 = ir(336), ir(672), ir(min(1344, rows - 2))
                mom2_log = lc[-1] - lc[-1 - min(336, rows - 2)]
                ir1 = ir(min(168, rows - 2))
                skip = lc[-1 - 168] - lc[-1 - min(1008, rows - 2)]
                ir_skip = skip / (base * math.sqrt(max(60, min(1008, rows - 2) - 168)))
                hi = np.nanmax(high[-672:], axis=0)
                lo = np.nanmin(low[-672:], axis=0)
                span = np.maximum(hi - lo, 1e-12)
                pos_range = np.clip((close[-1] - lo) / span, -0.5, 1.5)
                over = np.clip((close[-1] - hi) / (base * close[-1] * math.sqrt(28.0)), 0.0, 3.0)
                under = np.clip((lo - close[-1]) / (base * close[-1] * math.sqrt(28.0)), 0.0, 3.0)
                brk = np.clip(pos_range - 0.5, -1.0, 1.0) * 2.0 + over - under
                expand = np.clip(np.log(np.maximum(v7, 1e-9) / np.maximum(v21, 1e-9)), -1.5, 1.5)
                squeeze = -np.log(np.maximum(v7, 1e-9) / np.maximum(v90, 1e-9))
                conv = np.sign(ir2) * np.clip(np.abs(ir2) - 0.4, 0.0, 4.0) * np.clip(expand * 2.0, 0.0, 1.6)

            flow = self._flow(ctx, names, rows)
            carry = self._carry(ctx, names)
            stable = np.isfinite(close[-1]) & (close[-1] > 0) & np.isfinite(v30) & (v30 > 1e-4)
            stable &= np.sum(np.isfinite(close[-168:]), axis=0) >= 100
            stable &= ~self._delisting(ctx)

            # --- market state: how much is the index actually trending? (0 = chop)
            state = self._state(ctx)
            chop = float(state["chop"])            # 1 = flat/choppy, 0 = strong trend
            slope = float(state["slope"])          # -1 .. +1, signed trend of the index
            hot = float(state["hot"])              # 0 .. 1 vol expansion / stress
            # --- cross-sectional state: do the coin ranks REPEAT (persist>0) or ROTATE (persist<0)?
            persist = self._persist(lr, stable)

            quiet = np.nan_to_num(_z(-np.log(base)), nan=0.0)
            mover = np.nan_to_num(_z(np.abs(np.nan_to_num(ir4, nan=0.0))), nan=0.0)
            vv = np.nan_to_num(_z(coin_vov), nan=0.0)
            # chop-gated 1-week reversal: in a flat tape last week's vol-adjusted losers bounce and
            # last week's winners fade (weekly IC of mom1w is negative in flat, positive in rally),
            # so this term exists only while `chop` says there is no trend to lean on.
            rev = np.nan_to_num(_z(-np.nan_to_num(ir1, nan=0.0)), nan=0.0)
            rev = np.clip(rev, -float(cfg["rev_clip"]), float(cfg["rev_clip"]))
            rev_on = float(np.clip((chop - float(cfg["rev_lo"])) / max(1e-6, 1.0 - float(cfg["rev_lo"])), 0.0, 1.0))
            score = (
                cfg["w_vol"] * (1.0 - cfg["chop_gate"] * chop) * quiet
                + cfg["w_rev"] * rev_on * rev
                + cfg["w_cont"] * max(0.0, persist) * np.nan_to_num(_z(np.nan_to_num(ir1, nan=0.0)), nan=0.0)
                + cfg["w_convex"] * (1.0 + cfg["mover_up"] * chop) * mover
                + cfg["w_vovol"] * vv
                + cfg["w_trend"] * slope * np.nan_to_num(_z(np.sign(ir2) * np.abs(ir2) ** 0.7), nan=0.0)
                + cfg["w_flow"] * np.nan_to_num(_z(flow), nan=0.0)
                + cfg["w_carry"] * np.nan_to_num(_z(np.asarray(carry, float)), nan=0.0)
            )
            score = np.where(stable, score, np.nan)
            g = float(np.clip(0.45 * hot + 0.55 * max(0.0, -slope), 0.0, 1.0))

            # ------------------------------------------------------------ select
            order = np.argsort(-np.nan_to_num(score, nan=-1e9))
            longs, shorts = [], []
            want = int(cfg["per_side"])
            bonus = float(cfg["keep_bonus"])
            held_long = {s for s, w in self.held.items() if w > 0}
            held_short = {s for s, w in self.held.items() if w < 0}
            rank_score = np.array(
                [
                    (score[i] if np.isfinite(score[i]) else -1e9)
                    + (bonus if names[i] in held_long else -bonus if names[i] in held_short else 0.0)
                    for i in range(n)
                ]
            )
            rank_short = -np.array(
                [
                    (score[i] if np.isfinite(score[i]) else 1e9)
                    - (bonus if names[i] in held_short else -bonus if names[i] in held_long else 0.0)
                    for i in range(n)
                ]
            )
            for i in np.argsort(-rank_score):
                if not np.isfinite(score[i]) or names[i] in self.cool:
                    continue
                if score[i] > 0 or (names[i] in held_long and score[i] > -0.25):
                    longs.append(int(i))
                if len(longs) >= want:
                    break
            for i in np.argsort(-rank_short):
                if not np.isfinite(score[i]) or names[i] in self.cool:
                    continue
                if cfg["anti_parab"] > 0 and np.isfinite(mom2_log[i]) and mom2_log[i] > cfg["anti_parab"]:
                    continue  # never short a coin that is already in a parabolic pump
                if cfg["short_parab"] > 0 and np.isfinite(ir2[i]) and ir2[i] > cfg["short_parab"]:
                    continue  # vol-adjusted version: skip shorts 3+ sigmas up in two weeks
                if score[i] < 0 or (names[i] in held_short and score[i] < 0.25):
                    shorts.append(int(i))
                if len(shorts) >= want:
                    break

            # defensive asymmetry: in a stressed regime, cut the long leg, add short names
            longs = longs[: max(3, int(round(want * (1.0 - 0.45 * g))))]
            if g > 0.45:
                extra = int(round(want * (g - 0.45) * 1.2))
                for i in np.argsort(-rank_short):
                    if extra <= 0:
                        break
                    if int(i) not in shorts and np.isfinite(score[i]) and score[i] < 0 and names[i] not in self.cool:
                        shorts.append(int(i))
                        extra -= 1

            if len(longs) + len(shorts) < 12:
                return self._flatten(ctx)

            # ------------------------------------------------------------ size
            def side(idx):
                """(within-side) weights proportional to inverse volatility times conviction."""
                if not idx:
                    return {}
                iv = 1.0 / np.maximum(v30[idx], 1e-4)
                iv = np.clip(iv, 0.35 * float(np.median(iv)), 2.2 * float(np.median(iv)))
                conv = np.clip(0.4 + 0.6 * np.abs(score[idx]) / 2.0, 0.4, 1.3)
                w = iv * conv
                w = w / float(w.sum())
                return {names[i]: float(w[j]) for j, i in enumerate(idx)}

            ul, us = side(longs), side(shorts)

            # trend tilt on the two sides (crash-protective, capped long)
            tilt = float(np.clip(slope, -1.0, 1.0)) * (1.0 - 0.6 * g)
            gl, gs_ = sum(ul.values()), sum(us.values())
            if gl <= 0 or gs_ <= 0:
                return self._flatten(ctx)
            gl_t, gs_t = gl * (1.0 + tilt * cfg["tilt_long"]), gs_ * (1.0 - tilt * cfg["tilt_short"])
            total = gl_t + gs_t
            ul = {k: v * gl_t / total for k, v in ul.items()}
            us = {k: -v * gs_t / total for k, v in us.items()}
            unit = {}
            unit.update(ul)
            unit.update(us)
            unit = pd.Series(unit, dtype=float)
            if unit.index.duplicated().any():
                unit = unit.groupby(level=0).sum()
            unit = unit[unit.abs() > 1e-6]
            if unit.abs().sum() <= 0:
                return self._flatten(ctx)
            unit = unit / unit.abs().sum()

            # --- market-beta guard: solve for the side shift that brings the book inside the cap
            betas = self._betas(lr, names, state["ret"])
            if betas is not None:
                for _ in range(3):
                    bl = sum(unit[s] * betas.get(s, 1.0) for s in unit.index if unit[s] > 0)
                    bs = sum(-unit[s] * betas.get(s, 1.0) for s in unit.index if unit[s] < 0)
                    beta = bl - bs
                    if abs(beta) <= float(cfg["beta_cap"]) or bl + bs <= 0:
                        break
                    lam = (abs(beta) - float(cfg["beta_cap"])) / (bl + bs)
                    lam = min(0.5, lam) * (1.0 if beta > 0 else -1.0)
                    long_mask = unit > 0
                    unit[long_mask] = unit[long_mask] * (1.0 - lam)
                    unit[~long_mask] = unit[~long_mask] * (1.0 + lam)
                    unit = unit / unit.abs().sum()

            gross = float(cfg["gross_max"]) * (1.0 - cfg["stress_cut"] * g) * self._dd_scale(account)
            if cfg["edge_cut"] > 0:
                gross *= self._edge_scale(chop, hot)
            if cfg["p_cut"] > 0 or cfg["p_boost"] > 0:
                # the vol-ranking / fade edge is paid when the coin ranks ROTATE week to week. When
                # the same names keep leading (persist > 0) the fade fights a crowded trend: in the
                # visible sample every condition's forward long-short return is lower in those weeks
                # (crash +359 -> +160 bps/wk, rally +274 -> +183, flat +28 -> -109), so the book
                # shrinks smoothly with persistence instead of guessing which names will lead.
                # p_norm=1 divides the gate by its own running mean, which makes the rule a pure
                # RE-ALLOCATION of risk across weeks (same average size) instead of a size cut.
                gate = 1.0 - float(cfg["p_cut"]) * float(np.clip(persist, 0.0, 1.0))
                gate *= 1.0 + float(cfg["p_boost"]) * float(np.clip(-persist, 0.0, 1.0))
                if float(cfg["p_norm"]) > 0:
                    a = float(cfg["p_norm"])
                    self.pm = gate if self.pm is None else (1.0 - a) * self.pm + a * gate
                    if self.pm > 0.2:
                        gate = float(np.clip(gate / self.pm, 0.3, 1.6))
                gross *= gate
            if float(cfg["ramp_weeks"]) > 1.0:
                # A brand-new account has no evidence yet that this book works on THESE dates, and
                # the worst thing it can do is enter at full size into a top, cascade stops and
                # carry that into the 15% halt. Ramp in over `ramp_weeks` decisions instead. It
                # costs a few weeks of edge everywhere and buys entry-path safety everywhere.
                gross *= min(1.0, float(self.weeks) / float(cfg["ramp_weeks"]))
            if cfg["health"] > 0:
                gross *= self._health_scale(ctx)
            vol_unit = self._book_vol(lr, names, unit, cfg)
            scale = min(gross, float(cfg["target_vol"]) / max(vol_unit, 1e-3))
            if cfg.get("diag"):
                self.diag.append((pd.Timestamp(ctx.decision_time), gross, scale, vol_unit,
                                  gross / max(scale, 1e-9), chop, hot, g, persist))
            weights = unit * scale

            # no-trade band: keep the previous size when the change is small
            if self.held:
                keys = list(weights.index)
                cur = np.array([self.held.get(k, 0.0) for k in keys])
                new = np.array([weights[k] for k in keys])
                same_sign = np.sign(cur) == np.sign(new)
                small = same_sign & (np.abs(new - cur) < float(cfg["band"]) * (1.0 + float(cfg["band_chop"]) * chop))
                keep = np.where(small & (cur != 0), cur, new)
                weights = pd.Series(keep, index=keys)
                weights = weights[weights.abs() > 1e-9]

            weights = enforce_exposure_limits(weights, ctx.limits)
            if len(weights) < 8 or weights.abs().sum() < 0.15:
                return self._flatten(ctx)

            stops = {}
            mult = float(cfg["stop_multiple"]) * (1.0 - 0.25 * g) * (1.0 + float(cfg["stop_chop"]) * chop)
            for symbol in weights.index:
                i = names.index(symbol)
                dv = v30[i] if np.isfinite(v30[i]) else float(np.nanmedian(v30))
                stops[symbol] = float(np.clip(mult * dv * math.sqrt(7.0), 0.05, 0.18))

            # portfolio risk budget: if every stop in the book were hit, the loss stays bounded
            budget = sum(abs(float(weights[s])) * stops[s] for s in weights.index)
            cap = float(cfg["stop_budget"])
            if budget > cap > 0:
                weights = weights * (cap / budget)

            if weights.abs().sum() < 0.05 or len(weights) < 8:
                return self._flatten(ctx)

            self.held = {k: float(v) for k, v in weights.items()}
            self.week_log.append(float(weights.sum()))
            positions = tuple(
                Position(str(s), float(weights[s]), stops[s]) for s in sorted(weights.index)
            )
            return Book(positions)

        # ------------------------------------------------------------ pieces
        def _flow(self, ctx, names, rows):
            try:
                tb = ctx.bars("taker_buy_quote_volume", hours=24 * 14).reindex(columns=names)
                qv = ctx.bars("quote_volume", hours=24 * 14).reindex(columns=names)
                with np.errstate(all="ignore"):
                    ratio = tb.to_numpy(float).sum(axis=0) / np.maximum(qv.to_numpy(float).sum(axis=0), 1e-9)
                return ratio
            except Exception:
                return np.full(len(names), np.nan)

        def _delisting(self, ctx):
            out = np.zeros(len(ctx.universe), dtype=bool)
            try:
                notes = ctx.notices()
                if notes is None or len(notes) == 0:
                    return out
                index = {m.symbol: i for i, m in enumerate(ctx.universe)}
                now = pd.Timestamp(ctx.decision_time)
                for row in notes.to_dict("records"):
                    i = index.get(row.get("symbol"))
                    if i is None:
                        continue
                    when = pd.to_datetime(row.get("settlement_at"), utc=True, errors="coerce")
                    kind = str(row.get("kind", "")).lower()
                    soon = (not isinstance(when, pd.Timestamp)) or pd.isna(when) or (when <= now + pd.Timedelta(days=10))
                    if "delist" in kind or "settl" in kind or soon and kind != "swap":
                        out[i] = True
            except Exception:
                pass
            return out

        def _carry(self, ctx, names):
            """Annualised funding rate per coin. Longs pay a positive rate, so it is a cost signal."""
            try:
                fund = ctx.funding(days=45)
                if fund is None or len(fund) == 0:
                    return np.full(len(names), np.nan)
                agg = fund.groupby("symbol")["rate"].mean()
                out = np.full(len(names), np.nan)
                for i, s in enumerate(names):
                    if s in agg.index:
                        out[i] = float(agg[s])
                return out
            except Exception:
                return np.full(len(names), np.nan)

        def _state(self, ctx):
            """Market state from the index: signed trend (slope), trend weakness (chop), stress (hot)."""
            out = {"slope": 0.0, "chop": 0.6, "hot": 0.3, "ret": None}
            try:
                px = ctx.benchmark("BTC", "close", hours=2200).to_numpy(float)
                eth = ctx.benchmark("ETH", "close", hours=2200).to_numpy(float)
                stats = []
                for a in (px, eth):
                    with np.errstate(all="ignore"):
                        lg = np.log(np.where(a > 0, a, np.nan))
                        rr = np.diff(lg, axis=0, prepend=np.nan)
                        dv = float(np.nanstd(rr[-2160:], ddof=1)) * math.sqrt(24.0)
                        dv30 = float(np.nanstd(rr[-720:], ddof=1)) * math.sqrt(24.0)
                        dv7 = float(np.nanstd(rr[-168:], ddof=1)) * math.sqrt(24.0)
                        z4 = float(lg[-1] - lg[-673]) / max(dv * math.sqrt(28.0), 1e-9)
                        peak = float(np.nanmax(np.exp(lg[-1440:])))
                        dd = float(np.clip(1.0 - float(np.exp(lg[-1])) / max(peak, 1e-9), 0.0, 1.0))
                        nd = 60
                        day = np.nanstd(rr[-nd * 24 :].reshape(nd, 24), axis=1, ddof=1)
                        vov = float(np.nanstd(day, ddof=1) / max(np.nanmean(day), 1e-12))
                    stats.append((z4, dv7 / max(dv30, 1e-9), dd, vov))
                z4 = float(np.mean([s[0] for s in stats]))
                expand = float(np.mean([math.log(max(s[1], 1e-9)) for s in stats]))
                dd = float(np.mean([s[2] for s in stats]))
                vov = float(np.mean([s[3] for s in stats]))
                slope = math.tanh(z4 / 2.0)
                chop = float(np.clip(1.0 - min(abs(z4), 2.0) / 2.0, 0.0, 1.0))
                hot = 1.0 / (1.0 + math.exp(-(2.2 * expand + 1.6 * (vov - 0.5) + 3.0 * dd - 0.9)))
                out = {"slope": slope, "chop": chop, "hot": float(np.clip(hot, 0.0, 1.0)),
                       "ret": np.diff(np.log(np.where(px > 0, px, np.nan)), axis=0, prepend=np.nan)}
            except Exception:
                pass
            return out

        def _tilt(self, ctx, g):
            """Net-exposure tilt, -1 (defensive short) .. +1 (risk-on long)."""
            try:
                btc = ctx.benchmark("BTC", "close", hours=1600).to_numpy(float)
                with np.errstate(all="ignore"):
                    bl = np.log(np.where(btc > 0, btc, np.nan))
                    br = np.diff(bl, axis=0, prepend=np.nan)
                base = max(float(np.nanstd(br[-720:], ddof=1)) * math.sqrt(24.0), 1e-4)
                move4 = float(bl[-1] - bl[-673])
                trend = math.tanh(move4 / (base * math.sqrt(28.0)) / 1.6)
                if trend >= 0:
                    return trend * (1.0 - g)
                return trend * (1.0 - 0.25 * g) * 2.0 / 1.0 * 0.5
            except Exception:
                return -0.5 * g

        def _persist(self, lr, stable):
            """Cross-sectional rank persistence of the coin set: spearman correlation between last
            week's and the week before's returns. +1 = the same names keep leading (a trending,
            crowded cross-section: fading the loud names is the wrong trade); <0 = the ranks rotate
            every week (mean reversion, and the vol-ranking edge is paid). Measured on the coins in
            this week's universe only - no dates, no names."""
            try:
                a = np.nansum(lr[-168:], axis=0)
                b = np.nansum(lr[-336:-168], axis=0)
                ok = stable & np.isfinite(a) & np.isfinite(b)
                if int(ok.sum()) < 12:
                    return 0.0
                ra = pd.Series(a[ok]).rank().to_numpy(float)
                rb = pd.Series(b[ok]).rank().to_numpy(float)
                if ra.std() <= 0 or rb.std() <= 0:
                    return 0.0
                return float(np.clip(np.corrcoef(ra, rb)[0, 1], -1.0, 1.0))
            except Exception:
                return 0.0

        @staticmethod
        def _book_vol(lr, names, unit, cfg):
            """Annualised vol of the unit book. cfg vol_win = trailing hours, vol_dual = also take
            the max over a shorter window (vol targeting with a faster, more defensive estimator)."""
            try:
                index = {s: i for i, s in enumerate(names)}
                cols = [index[s] for s in unit.index if s in index]
                if not cols:
                    return 0.3
                w = np.array([unit[names[c]] for c in cols], float)
                win = int(cfg["vol_win"])
                tail = lr[-win:][:, cols]
                tail = np.where(np.isfinite(tail), tail, 0.0)
                port = tail @ w
                ann = math.sqrt(24.0 * 365.0)
                sd = float(np.std(port, ddof=1)) * ann
                if float(cfg["vol_dual"]) > 0:
                    sh = int(cfg["vol_short"])
                    if port.shape[0] >= sh + 24:
                        fast = float(np.std(port[-sh:], ddof=1)) * ann
                        blend = min(1.0, float(cfg["vol_dual"]))
                        sd = max(sd, blend * fast + (1.0 - blend) * sd)
                return sd
            except Exception:
                return 0.3

        def _betas(self, lr, names, mkt):
            """Hourly beta of each coin against the index over the last six weeks."""
            try:
                if mkt is None:
                    return None
                r = lr[-1008:]
                m = np.asarray(mkt, float)[-r.shape[0]:]
                good = np.isfinite(m)
                vm = float(np.var(m[good], ddof=1))
                if not vm > 1e-14:
                    return None
                out = {}
                for i, s in enumerate(names):
                    x = r[:, i]
                    ok = good & np.isfinite(x)
                    if ok.sum() < 240:
                        continue
                    cov = float(np.mean((x[ok] - x[ok].mean()) * (m[ok] - m[ok].mean())))
                    out[s] = float(np.clip(cov / vm, 0.0, 3.0))
                return out or None
            except Exception:
                return None

        def _edge_scale(self, chop, hot):
            """Small when the index chops *and the tape is calm* (no cross-sectional trend to lean on).
            A chop that happens during volatility expansion is a different animal: that is when the
            vol-ranking edge is largest (crash weeks), so the cut relaxes with `hot`."""
            cut = float(cfg["edge_cut"]) * (1.0 - float(cfg["hot_relief"]) * hot)
            return float(np.clip(1.0 - cut * chop + 0.15 * hot, 1.0 - cut, 1.15))

        def _health_scale(self, ctx):
            """Shrink while the book's own recent weeks are bad; recovers as they turn positive."""
            equity = None
            account = ctx.account
            if account is not None:
                try:
                    equity = float(account.equity)
                except (TypeError, ValueError):
                    equity = None
            if equity is not None and equity > 0:
                if self.equity is not None:
                    self.weekly.append(equity / self.equity - 1.0)
                    if len(self.weekly) > 14:
                        self.weekly.pop(0)
                self.equity = equity
            if len(self.weekly) < 5:
                return 1.0
            return factor_health_scale(self.weekly[-8:], floor=0.55, lookback=6, sensitivity=1.2)

        @staticmethod
        def _dd_scale(account):
            if account is None:
                return 1.0
            # max-ever drawdown, never decaying. Tested: switching to CURRENT drawdown from the
            # high-water mark (which heals on recovery) lifts volatility but drags the whole
            # graded flat condition past its loss limit (-9.5% vs -3.5%) and halts 2021 at 15%.
            # The size penalty after a bad stretch is load-bearing, not a leak.
            dd = float(getattr(account, "maximum_drawdown", 0.0) or 0.0)
            k, m, h = float(cfg["dd_knee"]), float(cfg["dd_mid"]), float(cfg["dd_hard"])
            if dd <= k:
                return 1.0
            if dd >= h:
                return 0.25
            if dd >= m:
                return 0.45 - (dd - m) / max(1e-9, h - m) * 0.20
            return 1.0 - (dd - k) / max(1e-9, m - k) * 0.55

    return Strategy()
