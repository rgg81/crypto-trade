# Top 40 V63 Participant Research Workflow

1. **Start from your lane**:
   - Round 1: copy `/work/kit/templates/strategy.py` and `/work/kit/templates/configuration.json` into `/work/lane/`.
   - Rounds 2–3: inspect `/work/lane/previous-round/feedback.md` first — pay close attention to **2x-cost fold performance**, **bear-fold resilience (`fold-1..fold-4`)**, **`|net|` and `|net|/gross`**, **walk-forward regime feedback**, and your **round-over-round risk delta** (never inflate volatility/drawdown to chase a single window!).
2. **Design for all-weather survival BEFORE tuning**:
   - Stay strictly inside your assigned strategy family and `<= 5` tunable parameters.
   - Build both layers of risk control into your baseline from Minute 1:
     - Layer 1: volatility-adaptive position stops (`stop_from_vol(..., limits=ctx.limits)` within `[0.03, 0.18]`).
     - Layer 2: `drawdown_risk_scale(ctx.account)` + `dual_window_vol(...)` + `enforce_exposure_limits(..., ctx.limits)` (plus optional `factor_health_scale(...)` and `crash_de_risk_scale(...)` for regime breaks and crash spikes).
   - **Test unseen market conditions, not just the historical tape!** The visible slice (2021-10..2023-06) is dominated by the 2021-Q4 top and the 2022 bear/collapse year — the sealed gate beyond the wall is an entirely different regime mix, so a book tuned to the visible slice's regimes will not transfer. Run the shipped **Market-Condition & Crisis Stress Lab** early and often:
     ```bash
     python /work/kit/stress_lab.py /work/lane --fast
     python /work/kit/stress_lab.py /work/lane --full --plateau
     ```
   - `stress_lab.py` runs an engine-aligned coupled replay (`1x` & `2x` costs, 3h delay, intrabar stops, funding, 15% governor, equal-weight ablation) PLUS **10 unseen synthetic disasters**: prolonged multi-quarter bear (`-55%/yr`), flash-crash alt cascades (`-30%` to `-50%`), violent V-bottom whipsaw (`-30% -> +55% -> -25%`), extended fee-draining chop, adverse funding inversion & short squeezes, `3x`-cost liquidity drought (`6h` delay), sign-flipped bear-mirrored tape, `-40%` delisting / 24h stale-bar faults, a single-name governance implosion (FTT-style: slow leak, `-85%` 36h waterfall, hostile funding, liquidity evaporation), and a multi-name collapse cascade (LUNA/USTC-style: three `-90%` cliffs weeks apart, market-wide contagion legs, broken names go untradeable).
3. **Commit early, stress-test thoroughly**:
   - Write working `/work/lane/strategy.py` and `/work/lane/configuration.json` early in the round and verify with BOTH:
     ```bash
     python /work/kit/check_lane.py /work/lane --family <your_assigned_family>
     python /work/kit/stress_lab.py /work/lane --full --plateau
     ```
   - `check_lane.py` verifies AST hygiene, parameter count (`<= 5`), family match, `|net| <= 0.45`, `|net|/gross <= 0.50`, stop bounds `[0.03, 0.18]`, effective breadth `>= 12`, and a 2-shock local stress canary.
4. **Spend the remaining clock on future-proof robustness, not curve-fitting**:
   - Fix any `FAIL`/`WARN` stress scenarios across all five classes — event shocks, regime-length tapes (prolonged bear, grinding altcoin winter, carry unwind, mirrored bear), path structure (whipsaw, chop, liquidity crunch, dominance rotation), market microstructure, and generic scale/sign transforms (funding compressed to 20% in both signs, dispersion halved/doubled around a preserved expected return, correlation forced toward a single common factor) — and eliminate any brittle parameter flagged by `--plateau` (`+-20%` perturbation) — the plateau test is BINDING at the host. A book that only defends (flat during rallies) or only survives 1.0x severity fails process discipline.
   - Re-run `check_lane.py` and `stress_lab.py --full --plateau --severity 1.5` after your final edit so your lane is clean and crisis-tested across the severity ladder when the round closes. `check_lane.py` covers the structural rules you must satisfy but is NOT the whole grader — passing it never guarantees the ladder verdict.

5. **V63 frontier testing (mandatory before committing)**:
   - Rally participation on the SYNTHETIC stress rungs is a hard per-rung floor (P6) — this is the
     unseen-scenario suite, separate from the aggregated tape scorecard of Section 3 in PARTICIPANT-RULES.md.
     Run the rally curve on every candidate:
     ```bash
     python /work/kit/stress_lab.py /work/lane --rally-curve synth_broad_momentum_rally --rally-curve synth_v_reversal_rebound --rally-curve synth_alt_season_rotation --rally-curve synth_liquidity_refill_bull --ladder 0.33 --ladder 1.0 --ladder 2.0 --json /work/lane/rally.json
     ```
     Every rung with `basket_gross >= 0.30` needs `capture_2x >= 0.15`. The shipped trend template
     FAILS this floor on breadth tapes — do not assume a momentum book passes by default.
   - Capacity (P4): `python /work/kit/stress_lab.py /work/lane --fast --capacity` — check the
     `capacity_curve` sharpe decay; rank-relevant.
   - Mechanism (P2): your family's declared mechanism will be certified against your realized P&L
     attribution (funding share / dispersion tercile / persistent-move share / rally share). Design
     so the mechanism you claim is the mechanism that PAYS.
   - Folds are fully transparent (P1/A6): all five predeclared training folds are the validation
     layer and every fold leg shows in your feedback. There is no development ladder: the IS
     verdict is process/discipline only, and every number past the wall stays sealed until the
     final reveal — build your own validation split instead (next step).
6. **Pre-register your self-test (mandatory lane artifacts)**:
   - Copy `/work/kit/templates/split.json` and `/work/kit/templates/self_test.json` into your lane as `SPLIT.json` / `SELF_TEST.json`.
   - Write `/work/lane/SPLIT.json`: `{"train_start": "...", "train_end": "...",
     "test_start": "...", "test_end": "..."}` — a test window strictly inside the visible slice
     (ending on or before the wall) that your final parameters never saw during tuning.
   - Write `/work/lane/SELF_TEST.json`: `{"net_sharpe": <your methodology's claimed test-window
     net Sharpe>, "train_sharpe": <optional>, "test_start": "...", "test_end": "...",
     "method": "<one line: how you produced the claim>"}`.
   - Verify the claim yourself before submitting:
     `python /work/kit/stress_lab.py /work/lane --selftest`
     The organizer replays the same windows with the kit engine. Claim-vs-replay mismatch
     (integrity) and claim-vs-sealed-window gap (optimism) are graded at reveal; an
     unreproducible claim fails the round. Declare a split you can defend.
