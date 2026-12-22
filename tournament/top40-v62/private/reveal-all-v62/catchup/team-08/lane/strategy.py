"""V62 carry-family strategy: crash-protected funding / perpetual-basis carry.

Mechanism (family: carry):
- Cross-sectional funding CARRY trade: short perps whose recent funding is
  persistently positive (crowded longs pay us), long perps whose funding is
  persistently negative (crowded shorts pay us and squeeze risk favors us).
- Traded on funding PERSISTENCE and TERM-STRUCTURE ACCELERATION (recent level
  vs its longer window) rather than raw spot level: a fresh funding spike is a
  blow-off we do not lean on, while a stable slope carries.
- Asymmetric semivolatility sizing: longs sized inverse to their upside
  semi-vol, shorts inverse to their downside semi-vol, so blow-up tails shrink.
- Leg beta neutralization: the short leg's notional is rescaled so beta-weighted
  long and short leg exposure approximately cancels against the basket.
- Crowded-funding unwind shield + liquidity-drought shield: gross is cut when
  the book's own equity curve decays (health t-stat), when the market is in a
  crash/funding-inversion regime, when hourly portfolio vol blows through
  target, and when basket quote volume dries up.
- Regime-legal rally sleeve: in confirmed up-regimes the book holds a modest
  net-long tilt (bounded by net/gross limits) so rally participation
  obligations are met; trend, drawdown and crash guards remove the sleeve
  before a grinding decline develops.
Two-layer risk control: stop_from_vol (layer 1) + drawdown_risk_scale /
dual_window_vol / enforce_exposure_limits / crash_de_risk_scale /
factor_health_scale (layer 2).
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
    factor_health_scale,
    stop_from_vol,
)


def _xs_z(s: pd.Series) -> pd.Series:
    sd = s.std()
    if not np.isfinite(sd) or sd <= 1e-12:
        return pd.Series(0.0, index=s.index)
    return ((s - s.mean()) / sd).clip(-2.5, 2.5)


def build_strategy(configuration):
    per_side = int(configuration.get("per_side", 8))
    stop_multiple = float(configuration.get("stop_multiple", 2.6))
    vol_target = float(configuration.get("vol_target", 0.09))
    max_gross = float(configuration.get("max_gross", 0.9))
    funding_days = int(configuration.get("funding_days", 120))

    accel_w = 0.30          # weight of funding term-structure slope (lean with slope)
    recent_days = 14        # recent funding window (days)
    prior_days = 60         # prior funding window (days)
    sleeve_frac = 0.34      # max net-long sleeve as share of gross
    vol_floor = 0.0006      # semi-vol regularization floor (hourly)
    squeeze_off = 0.55      # short-leg cut when the up-regime gate is full

    class CarryBook:
        def __init__(self):
            self._eq_hist = []

        # ---------- funding features (causal, settlement-based) ----------
        def _funding_stats(self, fund_df, until):
            if fund_df is None or fund_df.empty:
                return None
            t = fund_df["funding_time"]
            recent = fund_df[t > until - pd.Timedelta(days=recent_days)]
            prior = fund_df[(t > until - pd.Timedelta(days=prior_days))
                            & (t <= until - pd.Timedelta(days=recent_days))]
            whole = fund_df[t > until - pd.Timedelta(days=prior_days)]
            r_mean = recent.groupby("symbol")["rate"].mean()
            p_mean = prior.groupby("symbol")["rate"].mean()
            n_all = whole.groupby("symbol")["rate"].count()
            pos_share = whole.assign(pos=(whole["rate"] > 0).astype(float)) \
                             .groupby("symbol")["pos"].mean()
            stats = pd.DataFrame({"r": r_mean, "p": p_mean, "n": n_all, "s": pos_share})
            stats["n"] = stats["n"].fillna(0.0)
            stats = stats[stats["n"] >= 12]
            if stats.empty:
                return None
            stats["r"] = stats["r"].fillna(0.0)
            stats["p"] = stats["p"].fillna(stats["r"])
            stats["s"] = stats["s"].fillna(0.5)
            return stats

        def decide(self, ctx):
            try:
                return self._decide(ctx)
            except Exception:
                return Book(())

        def _decide(self, ctx):
            if getattr(ctx.account, "halted", False):
                return Book(())
            universe = [m.symbol for m in ctx.universe]
            if len(universe) < 12:
                return Book(())

            close = ctx.bars("close", hours=24 * 7 * 14, symbols=universe)
            close = close.where(close > 0.0).ffill()
            close = close.dropna(axis=1, thresh=24 * 7 * 8)
            tradable = list(close.columns)
            n_need = 2 * min(per_side, 6)
            if len(tradable) < n_need:
                return Book(())

            # causal equity history for the factor-health throttle
            eq = float(getattr(ctx.account, "equity", 0.0) or 0.0)
            if eq > 0.0:
                if not self._eq_hist:
                    self._eq_hist.append(eq)
                else:
                    self._eq_hist.append(eq)
                if len(self._eq_hist) > 60:
                    self._eq_hist = self._eq_hist[-60:]
            wk_rets = [b / a - 1.0 for a, b in zip(self._eq_hist, self._eq_hist[1:]) if a > 0.0]

            returns = np.log(close).diff()

            # ---------- funding carry signal ----------
            fund_df = ctx.funding(days=min(funding_days, 180), symbols=tradable)
            stats = self._funding_stats(fund_df, ctx.decision_time)
            if stats is None:
                return Book(())
            stats = stats.reindex([s for s in stats.index if s in tradable])
            if len(stats) < n_need:
                return Book(())
            # long receive-carry (negative funding), short pay-carry (positive),
            # scaled by settlement persistence; fresh funding spikes (rising
            # slope on the side we would carry) are blow-offs -> vetoed
            z_level = _xs_z(stats["r"])
            z_accel = _xs_z(stats["r"] - stats["p"])
            persist = (0.5 + (stats["s"] - 0.5).abs()).clip(0.5, 1.0)
            score = (-z_level * persist + accel_w * z_accel).dropna()
            score = score[np.isfinite(score)]
            if len(score) < n_need:
                return Book(())

            ranked = score.sort_values()
            n_side = min(per_side, max(3, len(ranked) // 2))
            shorts = list(ranked.index[:n_side])
            longs = list(ranked.index[-n_side:])
            # score-proportional tilt inside each leg (stronger crowding -> bigger)
            l_mag = score[longs].abs().clip(lower=0.3)
            s_mag = score[shorts].abs().clip(lower=0.3)

            # ---------- regime gate (trend/mom/breadth vs slow trend) ----------
            # Conservative engagement: the sleeve only turns on in confirmed,
            # broad up-regimes and dies immediately under drawdown scalers.
            btc = ctx.benchmark("BTC", "close", hours=24 * 7 * 27)
            btc = btc.where(btc > 0.0).ffill().dropna()
            gate = 0.0
            if len(btc) >= 24 * 7 * 20:
                fast = float(btc.tail(24 * 7 * 13).mean())
                slow = float(btc.tail(24 * 7 * 26).mean())
                last = float(btc.iloc[-1])
                trend = float(np.clip((fast / slow - 1.0) / 0.05, 0.0, 1.0))
                mom = float(np.clip((last / slow - 1.0) / 0.15, 0.0, 1.0))
                breadth = float((close.tail(24 * 7 * 13).mean()
                                 > close.tail(24 * 7 * 26).mean()).mean())
                br = float(np.clip((breadth - 0.45) / 0.25, 0.0, 1.0))
                gate = min(trend, mom, br)

            # ---------- asymmetric semivol sizing ----------
            tail = returns.tail(24 * 28)
            neg_sv = np.sqrt((tail.clip(upper=0.0) ** 2).mean())
            pos_sv = np.sqrt((tail.clip(lower=0.0) ** 2).mean())
            l_scale = l_mag / (pos_sv[longs] + vol_floor)
            s_scale = s_mag / (neg_sv[shorts] + vol_floor)
            l_scale = l_scale / l_scale.sum()
            s_scale = s_scale / s_scale.sum()
            # crowded-funding squeeze shield: up-regimes lean the shorts down
            s_mult = 1.0 - squeeze_off * gate

            # ---------- leg beta neutralization vs basket ----------
            look = returns[list(tradable)].tail(24 * 7 * 10)
            bench = look.mean(axis=1)
            bm = look.mul(bench, axis=0).mean() - look.mean() * bench.mean()
            bv = float((bench ** 2).mean() - bench.mean() ** 2)
            beta = (bm / max(bv, 1e-12)).clip(-1.5, 3.0)
            beta_l = float((l_scale * beta[longs]).sum())
            beta_s = float((s_scale * beta[shorts]).sum())
            scale_s = 1.0
            if abs(beta_s) > 1e-6 and np.isfinite(beta_l / beta_s):
                scale_s = float(np.clip(beta_l / beta_s, 0.6, 1.6))

            unit = pd.Series(0.0, index=longs + shorts, dtype=float)
            unit.loc[longs] = 0.5 * l_scale.to_numpy()
            unit.loc[shorts] = -0.5 * scale_s * s_mult * s_scale.to_numpy()
            gross_unit = float(unit.abs().sum())
            if gross_unit <= 0.0:
                return Book(())
            unit = unit / gross_unit

            # ---------- regime / risk scalers ----------
            pvol = dual_window_vol(returns, unit)
            dd_scale = drawdown_risk_scale(ctx.account, soft_dd=0.04, hard_dd=0.09, min_scale=0.20)
            health = factor_health_scale(wk_rets, floor=0.35, lookback=6, sensitivity=1.0)
            crash = crash_de_risk_scale(close[tradable], drop_7d=-0.10,
                                        vol_spike_ratio=1.7, min_scale=0.30)
            qv = ctx.bars("quote_volume", hours=24 * 7 * 12, symbols=tradable)
            qv_recent = float(np.nanmean(qv.tail(24 * 3).to_numpy()))
            qv_base = float(np.nanmean(qv.to_numpy()))
            liq = 1.0
            if qv_base > 0.0:
                ratio_q = qv_recent / qv_base
                if np.isfinite(ratio_q):
                    liq = float(np.clip((ratio_q - 0.30) / 0.35, 0.45, 1.0))

            gross = min(max_gross, float(ctx.limits.gross) * 0.98,
                        vol_target / max(pvol, 1e-3))
            gross *= dd_scale * health * crash * liq
            if gross < 0.05:
                return Book(())

            # ---------- rally sleeve: trend-gated net-long tilt ----------
            gate = gate * dd_scale * crash

            w = unit * gross
            target_net = float(unit.sum()) * gross + sleeve_frac * gate * gross
            w = w + (target_net - float(w.sum())) / float(len(w))

            w = enforce_exposure_limits(w, ctx.limits)
            if w.empty or float(w.abs().sum()) < 0.08:
                return Book(())

            daily_vol = returns[list(w.index)].tail(7 * 24).std() * np.sqrt(24.0)
            default_stop = float(np.clip(0.10, ctx.limits.min_stop, ctx.limits.max_stop))
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits).fillna(default_stop)
            positions = [
                Position(sym, float(wt), float(min(max(stops.get(sym, default_stop),
                                                       ctx.limits.min_stop), ctx.limits.max_stop)))
                for sym, wt in sorted(w.items())
            ]
            if not positions:
                return Book(())
            return Book(tuple(positions))

    return CarryBook()
