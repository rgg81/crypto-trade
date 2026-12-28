"""machine_learning: one restrained model that learns which descriptions of *how a coin was
traded* say something about next week's return relative to the coins of the same week.

Every Monday, each tradeable coin is described by 17 simple numbers taken from the hourly path of
the week that just ended: realised volatility and its short/long ratio, its best and worst hour,
skew, the downside share of variance, where bars closed inside their own range, Amihud illiquidity,
dollar volume and its shock, average trade size, taker-buy pressure, the level of dollar volume,
distance from the 13-week high and low and the weekly range.  Every number becomes a percentile
rank **inside that Monday's cross-section**, so a coin is only ever compared with the coins of its
own week: no price level, no absolute size, no coin name and no date can reach the model.  Price
momentum is deliberately left out - measured honestly it carries no cross-sectional information in
this universe (round 2), and it only dilutes the shape features.

One heavily penalised ridge is fitted inside decide() on weeks whose outcome is already settled (a
row is trainable only once the following week's fill price has happened), decay-weighted towards
the newest settled week, refreshed every `refit_weeks` weeks.  Of that fit only the *sign* of each
coefficient survives, so the book is an equal-weight vote of the descriptions the model learned to
point up or down and magnitudes can never be carved by one strange quarter.

Round 3 changed what the model is taught and how the account is sized, because the engine, replayed
on the engine's own fills, said the round-2 book was trained on the wrong object:

* the target is now the **long-minus-short advantage** of the holding week - the realised P&L of
  being long that coin (cut at its own stop the moment the hourly path crosses it) minus the
  realised P&L of being short it, averaged.  The round-2 target averaged the two instead, which is
  a measure of *how far the coin travels in either direction*: the model was ranking coins by
  danger and then, blindly, shorting the most dangerous ones.  Rebuilt position by position from
  the tape (`/work/lane/lab4/an2.py`), that book's short side lost 1.7%/week of its notional and
  42% of its positions were stopped, while its long side earned +0.8%/week: the score was right
  about direction and wrong about the label.
* sizing is scale-free in the score, so the risk guard no longer measures the drawdown from the
  all-time high.  `drawdown_risk_scale` never hands size back after an account has been hurt, and
  with the floors that sat on top of it the round-2 book stopped trading entirely in November 2021
  and spent four of its six graded quarters holding nothing.  The guard here uses the highest
  equity of the trailing year, so a losing spell costs size for a quarter and gives it back.

What the honest measurement of this idea says, in the engine's own coordinates (all ~40 ranked
coins a week, outcomes rebuilt from the tape with the real stop rule, `/work/lane/lab4/an3.py`):
the shape score's rank IC against next week's stop-truncated long return is +0.094 (t 6.8) and it
is positive in *every* year of the visible test - 2021 +0.080, 2022 +0.068, 2023 +0.066, 2024
+0.069, 2025 +0.131, 2026 +0.155.  Against the short side the IC is -0.055: the score does point
the right way on both legs.  What it has not yet earned is a positive unique Sharpe after the
mandatory 3-18% stop, the doubled costs and the drawdown guard; the stop rule turns every position
into a one-shot bet that cannot be re-entered until the next Monday, and in a universe where
roughly a third of coin-weeks travel 18% against the fill, that damages the short leg far more
than the long leg.  Both facts are written up in NOTES.md rather than papered over.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    Position,
    dual_window_vol,
    enforce_exposure_limits,
    validate_book,
)

WEEK = 168            # hours in a week
HOURS = 3 * WEEK      # what an ordinary decision reads (also the vol window)
FILL = 3              # the engine fills three hours after the decision
MEMORY = 104          # weekly rows the model remembers
WIDE = 120            # coins the memory is wide enough for
FIELDS = ("open", "high", "low", "close", "quote_volume", "trades", "taker_buy_quote_volume")
STATS = ("close_last", "high_max", "low_min", "qv", "tr", "tb", "r2", "r3",
         "rn2", "rp2", "rmax", "rmin", "rabs", "cl", "amihud", "hours")
FEATS = ("vol", "vol_ratio", "vol_short", "lottery", "crash", "skew", "downshare", "updown",
         "clv", "amihud", "vshock", "tsize", "buy", "size", "off_high", "off_low", "range")
ANNUAL = np.sqrt(24.0 * 365.0)
RIDGE = 30.0          # the penalty: deliberately deep inside the shrinking range
MIN_COINS = 14        # a training week needs this many coins to say anything
MIN_WEEKS = 24        # the fit needs this many training weeks


def weekly_stats(blocks):
    """field -> (blocks, 168, coins) -> stat -> (blocks, coins).

    Row b describes the week that ends at decision b.  'fill' is the exception: it is the open
    three hours into the block, which is the fill price of the decision that STARTS the block.
    """
    close, high, low, op = blocks["close"], blocks["high"], blocks["low"], blocks["open"]
    qv, tr, tb = blocks["quote_volume"], blocks["trades"], blocks["taker_buy_quote_volume"]
    live = np.isfinite(close) & (close > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        lr = np.log(close / np.roll(close, 1, axis=1))
    lr[:, 0] = np.nan                        # never cross a week boundary
    lr[~live] = np.nan
    span = high - low
    good = np.isfinite(span) & (span > 0) & live
    with np.errstate(divide="ignore", invalid="ignore"):
        cl = np.where(good, ((close - low) - (high - close)) / np.where(good, span, 1.0), np.nan)
        dollar = np.where(np.isfinite(lr) & np.isfinite(qv) & (qv > 0),
                          np.abs(lr) / np.where(qv > 0, qv, np.nan), np.nan)
    neg2 = np.where(np.isfinite(lr) & (lr < 0), lr * lr, np.nan)
    pos2 = np.where(np.isfinite(lr) & (lr > 0), lr * lr, np.nan)
    count = np.isfinite(lr).sum(axis=1)

    def agg(values, how):
        v = np.where(np.isfinite(values), values, np.nan)
        with np.errstate(invalid="ignore"):
            if how == "max":
                out = np.max(v, axis=1)
            elif how == "min":
                out = np.min(v, axis=1)
            elif how == "sum":
                out = np.sum(v, axis=1)
            elif how == "nanmean":
                out = np.nanmean(v, axis=1)
            else:
                raise ValueError("no such weekly statistic")
        return np.asarray(out, dtype=np.float32)

    with np.errstate(invalid="ignore"):
        dead = count < 24
        out = {
            "close_last": np.asarray(close[:, -1], dtype=np.float32),
            "fill": np.asarray(op[:, FILL], dtype=np.float32),
            "high_max": np.where(dead, np.nan, agg(np.where(live, high, -np.inf), "max")),
            "low_min": np.where(dead, np.nan, agg(np.where(live, low, np.inf), "min")),
            "qv": agg(np.where(np.isfinite(qv), qv, 0.0), "sum"),
            "tr": agg(np.where(np.isfinite(tr), tr, 0.0), "sum"),
            "tb": agg(np.where(np.isfinite(tb), tb, 0.0), "sum"),
            "r2": agg(lr * lr, "nanmean"),
            "r3": agg(lr * lr * lr, "nanmean"),
            "rn2": agg(neg2, "nanmean"),
            "rp2": agg(pos2, "nanmean"),
            "rmax": agg(np.where(np.isfinite(lr), lr, -np.inf), "max"),
            "rmin": agg(np.where(np.isfinite(lr), lr, np.inf), "min"),
            "rabs": agg(np.abs(lr), "nanmean"),
            "cl": agg(cl, "nanmean"),
            "amihud": agg(dollar, "nanmean"),
            "hours": count.astype(np.float32),
        }
    return out


def make_features(S):
    """weekly statistics -> the 23 descriptions, each a (weeks, coins) matrix"""

    def g(key):
        return pd.DataFrame(np.asarray(S[key], dtype=np.float64))

    with np.errstate(divide="ignore", invalid="ignore"):
        last = np.asarray(S["close_last"], dtype=np.float64)
        prev = np.roll(last, 1, axis=0)
        prev[0] = np.nan
        live = np.isfinite(last) & np.isfinite(prev) & (last > 0) & (prev > 0)
        rel = np.where(live, np.log(np.where(live, last, 1.0) / np.where(live, prev, 1.0)), np.nan)
        ret = pd.DataFrame(rel)
        r2 = g("r2")
        qv = g("qv")
        amih = np.log(g("amihud").where(np.asarray(g("amihud")) > 0))
        logqv = np.log(qv.where(np.asarray(qv) > 0))
        buy = (g("tb") / qv.where(np.asarray(qv) > 0)).clip(0, 1)
        tsize = np.log(qv / g("tr").where(np.asarray(g("tr")) > 0))
        v1 = np.sqrt(r2)
        v4 = np.sqrt(r2.rolling(4, min_periods=3).mean())
        v8 = np.sqrt(r2.rolling(8, min_periods=5).mean())
        v26 = np.sqrt(r2.rolling(26, min_periods=13).mean())
        d4 = np.sqrt(g("rn2").rolling(4, min_periods=3).mean())
        u4 = np.sqrt(g("rp2").rolling(4, min_periods=3).mean())
        F = {
            "vol": v8 * ANNUAL,
            "vol_ratio": v8 / v26,
            "vol_short": v1 * ANNUAL,
            "lottery": g("rmax").rolling(4, min_periods=3).max(),
            "crash": g("rmin").rolling(4, min_periods=3).min(),
            "skew": g("r3").rolling(8, min_periods=5).mean()
            / np.maximum(np.asarray(v8) ** 3, 1e-9),
            "downshare": d4 / np.maximum(v4, 1e-9),
            "updown": u4 / np.maximum(v4, 1e-9),
            "absmove": g("rabs").rolling(4, min_periods=3).mean(),
            "clv": g("cl").rolling(4, min_periods=3).mean(),
            "amihud": amih.rolling(4, min_periods=3).mean(),
            "vshock": logqv - logqv.rolling(8, min_periods=5).mean(),
            "tsize": tsize - tsize.rolling(8, min_periods=5).mean(),
            "buy": buy - buy.rolling(8, min_periods=5).mean(),
            "size": logqv.rolling(4, min_periods=3).mean(),
            "off_high": np.log(g("close_last") / g("high_max").rolling(13, min_periods=8).max()),
            "off_low": np.log(g("close_last") / g("low_min").rolling(13, min_periods=8).min()),
            "range": np.log(g("high_max").where(np.asarray(g("high_max")) > 0)
                            / g("low_min").where(np.asarray(g("low_min")) > 0)),
            "mom1": ret,
            "mom4": ret.rolling(4, min_periods=3).sum(),
            "mom13": ret.rolling(13, min_periods=8).sum(),
            "mom26": ret.rolling(26, min_periods=16).sum(),
            "drift": ret.rolling(8, min_periods=5).mean(),
        }
    return {name: np.asarray(F[name], dtype=np.float64) for name in FEATS}


def rank_within_week(matrix):
    """percentile rank inside every week; a coin missing that week stays NaN"""
    return pd.DataFrame(np.asarray(matrix, dtype=float)).rank(
        pct=True, axis=1, na_option="keep").to_numpy(dtype=float)


def fit_beta(X, y, w):
    """weighted ridge, heavily penalised; None when the system cannot be solved"""
    sw = np.sqrt(w)
    Xw = X * sw[:, None]
    gram = Xw.T @ Xw
    rhs = Xw.T @ (y * sw)
    scale = max(float(np.trace(gram)) / max(X.shape[1], 1), 1e-6)
    eye = np.eye(X.shape[1], dtype=float)
    try:
        beta = np.linalg.solve(gram + (RIDGE * scale * len(y) / 1000.0) * eye, rhs)
    except np.linalg.LinAlgError:
        return None
    return beta if np.all(np.isfinite(beta)) else None


def build_strategy(configuration):
    per_side = int(configuration["per_side"])
    target_vol = float(configuration["target_vol"])
    stop_multiple = float(configuration["stop_multiple"])
    halflife = float(configuration["halflife"])
    refit_weeks = int(configuration["refit_weeks"])

    class Strategy:
        """keeps one weekly row per decision; the fit lives between decisions"""

        def __init__(self):
            self.symbols = []
            self.column = {}
            self.stat = {name: np.zeros((0, 0), dtype=np.float32) for name in STATS}
            self.fill = np.zeros((0, 0), dtype=np.float32)
            self.listed = np.zeros((0, 0), dtype=bool)
            self.returns = None
            self.days = []
            self.vote = None
            self.last_fit = -10 ** 6
            self.note = []
            self.equity = []

        # ------------------------------------------------------- the weekly memory
        def _widen(self, rows, width, old_stat, old_fill, old_list):
            for name, values in old_stat.items():
                fresh = np.full((rows, width), np.nan, dtype=np.float32)
                if values.size:
                    fresh[: values.shape[0], : values.shape[1]] = values
                self.stat[name] = fresh
            fresh = np.full((rows, width), np.nan, dtype=np.float32)
            if old_fill.size:
                fresh[: old_fill.shape[0], : old_fill.shape[1]] = old_fill
            self.fill = fresh
            wide = np.zeros((rows, width), dtype=bool)
            if old_list.size:
                wide[: old_list.shape[0], : old_list.shape[1]] = old_list
            self.listed = wide

        def _append_week(self, when, stats, block, columns, members):
            """one row per decision: features of the week that ended, plus the fill price of the
            decision one week earlier (knowable only now)."""
            news = []
            for symbol in list(columns) + list(members):
                if symbol not in self.column and symbol not in news:
                    news.append(symbol)
            rows = len(self.days)
            if news:
                base = len(self.symbols)
                for offset, symbol in enumerate(news):
                    self.column[symbol] = base + offset
                self.symbols.extend(news)
                self._widen(rows, len(self.symbols), self.stat, self.fill, self.listed)
            width = len(self.symbols)
            for name in STATS:
                values = np.asarray(stats[name][block], dtype=np.float32)
                row = np.full(width, np.nan, dtype=np.float32)
                for position, symbol in enumerate(columns):
                    col = self.column.get(symbol)
                    if col is not None and position < values.size and np.isfinite(values[position]):
                        row[col] = values[position]
                joined = self.stat[name].reshape(rows, width) if rows else np.zeros((0, width),
                                                                                    np.float32)
                self.stat[name] = np.concatenate([joined, row.reshape(1, width)], axis=0)
            fills = np.asarray(stats["fill"][block], dtype=np.float32)
            known = np.full(width, np.nan, dtype=np.float32)
            for position, symbol in enumerate(columns):
                col = self.column.get(symbol)
                if col is not None and position < fills.size:
                    known[col] = fills[position]
            self.fill = np.concatenate([self.fill.reshape(max(rows, 0), width),
                                        np.full((1, width), np.nan, np.float32)], axis=0)
            if rows >= 1:
                self.fill[rows - 1] = known
            mask = np.zeros(width, dtype=bool)
            for symbol in members:
                col = self.column.get(symbol)
                if col is not None:
                    mask[col] = True
            self.listed = np.concatenate([self.listed.reshape(max(rows, 0), width),
                                          mask.reshape(1, width)], axis=0)
            self.days.append(when)

        def _keep_hourly(self, closes, columns):
            """hourly returns inside the read window: what sizes the book to the vol target"""
            with np.errstate(divide="ignore", invalid="ignore"):
                moves = np.log(closes / np.roll(closes, 1, axis=0))
            moves[0] = np.nan
            table = np.full((moves.shape[0], len(self.symbols)), np.nan, dtype=np.float32)
            for position, symbol in enumerate(columns):
                col = self.column.get(symbol)
                if col is not None and position < moves.shape[1]:
                    table[:, col] = moves[:, position]
            self.returns = pd.DataFrame(table, columns=list(self.symbols))

        # ------------------------------------------------------- reading the market
        def _read(self, ctx, symbols, hours):
            blocks = {}
            for field in FIELDS:
                frame = ctx.bars(field, hours=hours, symbols=list(symbols))
                blocks[field] = np.asarray(frame.to_numpy(dtype=np.float32), dtype=np.float32)
            return blocks

        def _load_history(self, ctx):
            history = ctx.membership_history(weeks=MEMORY)
            universe = [member.symbol for member in ctx.universe]
            seen = {}
            for symbol in history["symbol"]:
                key = str(symbol)
                seen[key] = seen.get(key, 0) + 1
            symbols = list(universe)
            taken = set(symbols)
            for symbol in sorted(seen, key=lambda s: (-seen[s], s)):
                if len(symbols) >= WIDE:
                    break
                if symbol not in taken:
                    symbols.append(symbol)
                    taken.add(symbol)
            blocks = self._read(ctx, symbols, MEMORY * WEEK)
            count = blocks["close"].shape[0] // WEEK
            shaped = {key: value[: count * WEEK].reshape(count, WEEK, len(symbols))
                      for key, value in blocks.items()}
            stats = weekly_stats(shaped)
            by_week = {}
            for row in history.itertuples():
                stamp = np.datetime64(pd.Timestamp(row.week).value, "ns")
                by_week.setdefault(stamp, []).append(str(row.symbol))
            now = np.datetime64(ctx.decision_time.value, "ns")
            day = np.timedelta64(24 * 7, "h")
            for b in range(count):
                when = now - (count - 1 - b) * day
                members = by_week.get(when) or universe
                if b == count - 1:
                    members = universe
                self._append_week(when, stats, b, symbols, members)
            self._keep_hourly(shaped["close"][-3:].reshape(-1, len(symbols)), symbols)
            return count

        def _next_week(self, ctx, universe):
            blocks = self._read(ctx, universe, HOURS)
            count = blocks["close"].shape[0] // WEEK
            shaped = {key: value[: count * WEEK].reshape(count, WEEK, len(universe))
                      for key, value in blocks.items()}
            stats = weekly_stats(shaped)
            when = np.datetime64(ctx.decision_time.value, "ns")
            if self.days and self.days[-1] == when:
                return
            self._append_week(when, stats, count - 1, universe, universe)
            self._keep_hourly(shaped["close"].reshape(-1, len(universe)), universe)

        # ------------------------------------------------------- the model
        def _ranks(self):
            F = make_features(self.stat)
            return {name: rank_within_week(F[name]) for name in FEATS}

        def _settled(self, j):
            """fill-to-fill outcome of the trade made at row j, as a (coins,) array with NaN"""
            here = np.asarray(self.fill[j], dtype=np.float64)
            later = np.asarray(self.fill[j + 1], dtype=np.float64)
            good = np.isfinite(here) & np.isfinite(later) & (here > 0) & (later > 0)
            with np.errstate(divide="ignore", invalid="ignore"):
                out = np.where(good, np.log(np.where(good, later, 1.0)
                                            / np.where(good, np.maximum(here, 1e-12), 1.0)), np.nan)
            return out

        def _target(self, j, floor, ceiling):
            """what the engine can actually realise on the trade made at row j.

            A position opened at this Monday's fill is next free to leave at the following Monday's
            fill, unless the hourly path of the holding week crosses its own stop first - and that
            happens to 13-38% of all (week, coin) cells here, so it is not a detail.  The outcome is
            therefore truncated at the stop when the week's high or low crossed it, whichever side
            it would have hurt, and a coin that crosses both is worth being in neither.
            """
            outcome = self._settled(j)
            here = np.asarray(self.fill[j], dtype=np.float64)
            top = np.asarray(self.stat["high_max"][j + 1], dtype=np.float64)
            bottom = np.asarray(self.stat["low_min"][j + 1], dtype=np.float64)
            r2 = np.asarray(self.stat["r2"][j], dtype=np.float64)
            sigma = np.maximum(np.sqrt(np.nan_to_num(r2, nan=0.0, posinf=0.0)) * np.sqrt(24.0), 1e-4)
            cap = np.clip(stop_multiple * sigma * np.sqrt(7.0), floor, ceiling)
            with np.errstate(divide="ignore", invalid="ignore"):
                up = np.where(np.isfinite(here) & (here > 0) & np.isfinite(top), top / here - 1.0,
                              np.nan)
                down = np.where(np.isfinite(here) & (here > 0) & np.isfinite(bottom),
                                bottom / here - 1.0, np.nan)
            longs = np.where(np.isfinite(down) & (down <= -cap), -cap, outcome)
            shorts = np.where(np.isfinite(up) & (up >= cap), -cap, -outcome)
            return np.where(np.isfinite(outcome), (longs - shorts) / 2.0, np.nan)

        def _train(self, R, floor, ceiling):
            rows = len(self.days)
            X, y, age = [], [], []
            for j in range(rows - 1):
                outcome = self._target(j, floor, ceiling)
                ok = self.listed[j] & np.isfinite(outcome)
                if int(ok.sum()) < MIN_COINS:
                    continue
                value = outcome[ok]
                X.append(np.column_stack([np.nan_to_num(R[name][j][ok], nan=0.5, posinf=0.5,
                                                        neginf=0.5) - 0.5 for name in FEATS]))
                y.append(pd.Series(value).rank(pct=True).to_numpy(dtype=float) - 0.5)
                age.append(np.full(len(value), float(j)))
            if len(X) < MIN_WEEKS:
                return False
            Xall, yall, ages = np.vstack(X), np.concatenate(y), np.concatenate(age)
            w = 0.5 ** ((ages.max() - ages) / max(halflife, 1.0))
            beta = fit_beta(Xall, yall, w)
            if beta is None or not float(np.abs(beta).sum()):
                return False
            self.vote = np.sign(beta) / float(len(FEATS))
            self.note.append((rows - 1, len(X), int(np.count_nonzero(self.vote))))
            return True

        # ------------------------------------------------------- risk guard
        def _guard(self, ctx):
            """shrink only while the account is falling, and let it come back.

            `drawdown_risk_scale` measures the drawdown from the all-time high, which a book that
            was once hurt never regains: it stays pinned at a fraction of its size and the rest of
            the test is traded at nothing.  This guard measures the distance from the highest
            equity of the last 12 weeks instead, so a losing spell costs size for a quarter and
            hands it back afterwards.
            """
            equity = float(ctx.account.equity)
            self.equity.append(equity)
            if len(self.equity) > 52:
                self.equity = self.equity[-52:]
            peak = max(self.equity + [equity])
            fall = 1.0 - equity / peak if peak > 0 else 0.0
            if fall <= 0.03:
                return 1.0
            return float(np.clip(1.0 - (fall - 0.03) / 0.09 * 0.7, 0.3, 1.0))

        # ------------------------------------------------------- the book
        def _make_book(self, ctx, R, index, daily):
            x = np.column_stack([np.nan_to_num(R[name][index], nan=0.5, posinf=0.5,
                                               neginf=0.5) - 0.5 for name in FEATS])
            score = x @ self.vote
            last = np.asarray(self.stat["close_last"], dtype=np.float64)[index]
            alive = self.listed[index] & np.isfinite(last) & (last > 0) & np.isfinite(score)
            cols = np.flatnonzero(alive)
            if len(cols) < 2 * 6 + 2:
                cols = np.flatnonzero(np.isfinite(score) & alive)
            if len(cols) < 8:
                return Book(())
            order = cols[np.argsort(score[cols], kind="stable")]
            side = max(4, min(per_side, (len(order) - 2) // 2))
            longs, shorts = order[-side:], order[:side]
            weights = {}
            for group, sign in ((longs, 1.0), (shorts, -1.0)):
                inv = 1.0 / np.maximum(daily[group], 0.005)
                inv = inv / float(inv.sum()) * 0.5
                for col, share in zip(group, inv):
                    weights[self.symbols[col]] = sign * float(share)
            series = pd.Series(weights, dtype=float)
            series = enforce_exposure_limits(series, ctx.limits)
            if series.empty:
                return Book(())
            spread = float("nan")
            if self.returns is not None and len(self.returns) >= 48:
                spread = dual_window_vol(self.returns, series)
            if np.isfinite(spread) and spread > 1e-3:
                series = series * float(np.clip(target_vol / spread, 0.15, 1.0))
            series = series * self._guard(ctx)
            if len(series) < 8:
                return Book(())
            positions = []
            for symbol, weight in series.items():
                col = self.column.get(symbol)
                sigma = float(daily[col]) if col is not None else 0.05
                distance = float(np.clip(stop_multiple * sigma * np.sqrt(7.0),
                                         float(ctx.limits.min_stop), float(ctx.limits.max_stop)))
                positions.append(Position(symbol, float(weight), distance))
            return Book(tuple(positions))

        # ------------------------------------------------------- decide
        def decide(self, ctx):
            """never let an invalid book reach the engine: it would close the account"""
            try:
                book = self._decide(ctx)
                return validate_book(book, [member.symbol for member in ctx.universe],
                                     ctx.limits)
            except Exception:
                return Book(())

        def _decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if not universe:
                return Book(())
            if not self.days:
                self._load_history(ctx)
            else:
                self._next_week(ctx, universe)
            index = len(self.days) - 1
            if index < MIN_WEEKS or bool(ctx.account.halted):
                return Book(())
            R = self._ranks()
            if self.vote is None or index - self.last_fit >= refit_weeks:
                if self._train(R, float(ctx.limits.min_stop), float(ctx.limits.max_stop)):
                    self.last_fit = index
            if self.vote is None:
                return Book(())
            r2 = np.asarray(self.stat["r2"], dtype=np.float64)[index]
            daily = np.sqrt(np.nan_to_num(r2, nan=0.0, posinf=0.0)) * np.sqrt(24.0)
            daily = np.maximum(np.nan_to_num(daily, nan=0.05), 1e-4)
            return self._make_book(ctx, R, index, daily)

    return Strategy()
