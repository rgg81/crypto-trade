# Top 40 V62 Participant SDK API (`t62sdk`)

Every strategy defines `build_strategy(configuration)` returning an object with `decide(self, ctx) -> Book` (and optional `fit(self, training)`).

## Core Types (`from t62sdk import ...`)
- `Book(positions: tuple[Position, ...])`: weekly target portfolio. Return `Book(())` when flat/halted.
- `Position(symbol: str, weight: float, stop: float)`: signed target weight and stop-loss fraction (`ctx.limits.min_stop <= stop <= ctx.limits.max_stop`, i.e., `[0.03, 0.18]`).
- `BookLimits`: always read `ctx.limits` at runtime rather than instantiating bare `BookLimits()`.
- `stop_from_vol(daily_vol, multiple, limits=ctx.limits)`: volatility-scaled stop distances clipped cleanly to `ctx.limits`.
- `xs_zscore(series)`, `funding_annualised(funding_df, days=...)`, `make_valid(...)`.

## V62 Two-Layer Risk Helpers (`from t62sdk import ...`)
- `drawdown_risk_scale(ctx.account, soft_dd=0.04, hard_dd=0.09, min_scale=0.20) -> float`
  Strictly causal trailing-drawdown risk multiplier derived from `ctx.account.equity` and `ctx.account.high_water`. Returns `1.0` while drawdown `<= soft_dd`, scales linearly down to `min_scale` at `hard_dd`, and stays defensive until recovery.
- `dual_window_vol(hourly_returns, weights, short_hours=168, long_hours=504) -> float`
  Annualized `max(7d_vol, 21d_vol)` of the proposed portfolio return series so exposure contracts immediately when volatility spikes.
- `enforce_exposure_limits(weights, ctx.limits, max_abs_net=0.45, max_net_ratio=0.48, min_breadth=13.0, max_share=0.22) -> pd.Series`
  Jointly enforces gross, single-name cap, `|net| <= max_abs_net`, `|net|/gross <= max_net_ratio`, single-name share, effective breadth, and `max_positions`.
- `factor_health_scale(weekly_returns, floor=0.30, lookback=6, sensitivity=1.0) -> float`
  Smooth causal gross throttle based on a factor's own trailing weekly return t-statistic — dials gross down toward `floor` during unfamiliar regime breaks or whipsaws.
- `crash_de_risk_scale(close, drop_7d=-0.12, vol_spike_ratio=1.80, min_scale=0.35) -> float`
  Smooth causal gross/tilt throttle combining 7-day equal-weight market drawdowns and 3d/30d volatility shock spikes.

## Market-Condition & Crisis Stress Lab (`/work/kit/stress_lab.py`)
Engine-aligned local simulator & 19-scenario unseen stress suite in five classes built strictly from `/work/data/training`:
```bash
python /work/kit/stress_lab.py /work/lane --fast              # 8-fold IS 1x/2x + 6 core unseen crises
python /work/kit/stress_lab.py /work/lane --full --plateau    # all 10 unseen crises + +-20% parameter plateau audit
python /work/kit/stress_lab.py /work/lane --crisis-only       # all 19 synthetic conditions only
```

## Context (`ctx`) Interface
- `ctx.decision_time`: UTC Monday timestamp.
- `ctx.universe`: tuple of `Member(symbol, rank, median_quote_volume)` (top 40 tradable perpetuals).
- `ctx.limits`: frozen `BookLimits` (`gross=1.0`, `max_abs_weight=0.15`, `min_stop=0.03`, `max_stop=0.18`, `max_positions=40`).
- `ctx.previous_book`: your previous valid `Book` (or `None` on week 1).
- `ctx.account`: live causal account state (`equity`, `high_water`, `cash`, `maximum_drawdown`, `halted`, `positions`).
- `ctx.bars(field, hours=..., symbols=...)`: causal 1h panel (`open`, `high`, `low`, `close`, `volume`, `quote_volume`, `trades`, `taker_buy_volume`, `taker_buy_quote_volume`).
- `ctx.funding(days=..., symbols=...)`: causal 8h funding settlements.
- `ctx.benchmark(role, field, hours=...)`: e.g. `ctx.benchmark("BTC", "close", hours=...)`.
- `ctx.notices()`: active lifecycle/delisting notices (`symbol`, `kind`, `announced_at`, `settlement_at`).
- `ctx.membership_history(weeks=...)`: historical weekly universe membership.

## Local Training Access (`from t14data import TrainingData`)
Read `/work/data/training` locally for fast research scripts (`td.panel("close")`, `td.funding()`, `td.membership()`).
