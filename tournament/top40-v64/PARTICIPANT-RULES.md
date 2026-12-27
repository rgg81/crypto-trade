# Top 40 V64 Participant Rules & All-Weather Risk Contract

Every submission in Top 40 V64 is judged at **both `1x` and `2x` trading costs** (`5 bps` fee + `2.5 bps` slippage base, 3-hour execution delay, actual funding settlements, impact surcharges). A book must survive the **worst cost view** (`2x`) and generalize across **crash, rally, and chop** regimes.

## 0. The Wall — V64 feedback geography (read this first)

The tape you receive is cut at a **published wall date** (`2023-06-26`, the end of the training
window in `docs/RULES.json`). Everything at or beyond the wall is SEALED until the final reveal:
the primary gate is the **104-week holdout window immediately past the wall**, plus a catchup
confirmation window. Consequences you must design for:

1. **Feedback is pre-wall only.** Every round's host feedback (curves, folds, crises, plateau,
   gate names) is computed exclusively from your own lane on the visible slice. No organizer
   number, rank, or verdict from beyond the wall exists during the field — not for you, not for
   anyone. There is nothing to memorize and nothing to fish for.
2. **The IS verdict is a process gate, not a performance ranking.** Rounds grade structure,
   discipline, risk gates, fold consistency, crisis/plateau survival and your replayed self-test.
   They do NOT rank books by visible-slice Sharpe, and no visible-slice Sharpe enters selection.
   Every structurally-admitted, process-passing book goes to the sealed gate (deterministic
   tie-breaks: last passing round, then lane identity).
3. **You own your own validation — pre-registered.** Every lane MUST ship `SPLIT.json` (a test
   window strictly inside the visible slice, with a train window before it) and `SELF_TEST.json`
   (the net Sharpe your own methodology claims on that test window, plus its date span). The
   organizer REPLAYS both windows with the kit engine and grades the **integrity delta**
   (claim vs replay) and, at reveal, the **optimism gap** (your pre-wall claim vs sealed-window
   performance). A claim the replay cannot reproduce is a fabrication failure, not a metric.
   Verify before submitting: `python /work/kit/stress_lab.py /work/lane --selftest`.
4. **The plateau test is binding.** Parameter perturbations (`--plateau`, +-20%) that flip your
   verdict fail structural admission — brittle books never reach the gate.

## 1. Structural Admission Gates (Checked Every Round)
1. **Assigned Strategy Family**: `configuration.json` MUST declare `"family"` matching your team's assigned family from:
   - `trend` — DIRECTIONAL sleeve
   - `neutral_relative_value` — MARKET-NEUTRAL sleeve
   - `carry` — MARKET-NEUTRAL sleeve
   - `regime_gated_mean_reversion` — MARKET-NEUTRAL sleeve
   - `convex_vol_breakout` — DIRECTIONAL sleeve

   **V64-A2 two-tier mandates**: the rally participation law binds DIRECTIONAL sleeves only. A
   MARKET-NEUTRAL sleeve is exempt from rally participation (tape scorecard AND the P6 synthetic
   floor) — a book mandated flat cannot be faulted for not riding a directional rally. Everything
   else binds both tiers: the per-window rally max-loss ban, crash/chop duties, materiality, the
   block-sign test, and the P2 mechanism registry. All-weather claims are NOT made per neutral
   sleeve: the all-weather certification belongs to the Stage-2 ensemble built from tiered specialists.
2. **Tunable Parameter Budget**: At most **`5`** numeric/boolean tunable parameters recursively across `configuration.json` (strings like `"family"` do not count).
3. **AST Source Review**: Only allowlisted scientific imports (`t62sdk`, `numpy`, `pandas`, `scipy`, `sklearn`, `statsmodels`, `lightgbm`, stdlib math/containers). No `open`/`eval`/`exec`/`compile`, no hardcoded date strings (`YYYY-MM-DD`), no hardcoded ticker strings (`*USDT`), and no epoch integer literals.

## 2. Book & Portfolio Risk Gates (`1x` and `2x` Costs)
- **Gross exposure**: `<= 1.00` (from `ctx.limits.gross`), single-position weight `|w_i| <= 0.15`, single-name gross share `<= 0.25`, `max_positions <= 40`.
- **BOTH net-exposure caps are enforced explicitly**:
  - **Absolute net exposure**: `|sum(w)| <= 0.45` (`net_exposure`)
  - **Net-to-gross ratio**: `|sum(w)| / sum(|w|) <= 0.50` (`net_to_gross_ratio`) — use `enforce_exposure_limits(weights, ctx.limits)` from `t62sdk` so low-gross weeks never breach `|net|/gross`.
- **Market beta**: `|market_beta| <= 0.50`.
- **Effective breadth**: `1 / sum((|w_i| / gross)^2) >= 12.0`.
- **Two-Layer "No-Surprise" Stop-Loss & Drawdown Architecture**:
  - **Layer 1 (position stop losses)**: every position stop MUST lie inside `ctx.limits` (**`[0.03, 0.18]`**, i.e., `3%` to `18%`). Use `stop_from_vol(daily_vol, multiple, limits=ctx.limits)` rather than flat maximum stops.
  - **Layer 2 (portfolio drawdown throttle)**: use `drawdown_risk_scale(ctx.account, soft_dd=0.04, hard_dd=0.09, min_scale=0.20)` and `dual_window_vol(returns, weights)` from `t62sdk` so exposure contracts smoothly before drawdowns ever threaten the caps.
- **Drawdown & Tail Caps**:
  - Full-path max hourly drawdown `<= 12.0%` (hard account halt governor at `15.0%`). The governor is **per measured phase**: at each sealed phase boundary (holdout/catchup start) the account risk overlay restarts — the halt flag clears, the high-water re-anchors to the boundary equity, and the desk carries its book into the new phase. A halt earned inside one phase cannot zero a later phase; it does fail the phase where it happened.
  - Crash-regime max drawdown `<= 10.0%`
  - Worst single-day loss `<= 4.0%` (`-0.04`)
  - Underwater duration `<= 13,140` hours, **measured relative to the tape** (R5-B): what counts is your book's longest underwater streak MINUS the equal-weight basket's own longest streak inside the same window — a market that never recovers does not convict every book for the same burial. On a healthy tape this reduces to the absolute wall. Active hour fraction `>= 10%`; turnover `<= 104x/yr`; fill costs `<= 5%/yr`; invalid decision share `<= 1%`.
- **Crisis-Fold Resilience Floor (IS, no averaging)**: a fold is a DESIGNATED CRISIS fold when its own basket outcome satisfies the frozen crash rule — fold basket return `<= -15%` OR fold drawdown `>= 35%` with net `< 0` — the same definition that classifies crash regime windows, applied at fold level. In this edition's frozen universe the designated visible set is `fold-1, fold-2, fold-6, fold-7, fold-8, fold-9`; sealed windows are tiered by the same rule at verdict time. Each crisis fold individually must pass its structural gates, keep max hourly drawdown `<= 10.0%`, and stay inside the crisis loss budget (fold net return `>= -2.25%`), AND the crisis folds COMPOUNDED must stay inside `crisis_set_maximum_loss` (`-9%` = `2.25% × 6 × 2/3`) — a book that dribbles losses through every collapse fold is not resilient. Under the V64 wall law, raw profitability does NOT bind fold-by-fold on the visible slice; the positive-fold fraction and bear Sharpe are ADVISORY in development replays and FULLY BINDING in sealed-gate replays. What binds every IS round: every fold clears ALL risk gates at every cost, the crisis survival wall above, account safety, and your pre-registered self-test integrity.
- **Overall Fold Gates (R5-B — sleeve-relative)**: a fold counts as WON when your fold return beats your own beta-clamped sleeve: `book_fold_return > clamp(realized_fold_beta, ±0.5) × basket_fold_return` — market direction is no longer part of the score; skill per unit of exposure you actually took is. Chronological training folds won `>= 4/5` (`62.5%`) at base costs and `>= 3/5` (`50%`) under the doubled-cost stress scenario — advisory on the never-crossing visible slice, BINDING on sealed replays; every fold passes its full risk gates at both costs regardless, in every replay.
- **Phase Decision Model (V64: regime-relative scorecard, not an absolute Sharpe floor)**: `holdout` and `catchup` — the sealed windows — are judged against the equal-weight basket path the window actually delivered — see Section 3 — plus a cadence-honest block sign test: at least `60%` of consecutive 13-week blocks in the phase must beat their own **vol-matched sleeve** (R5-B: block mean of `book_ret − basket_ret × (block σ_book / block σ_basket)` `> 0`), the same vol-matching the pre-registered signal test applies. There is no point-Sharpe hurdle and no confidence-interval hurdle on these short windows; structural safety gates (drawdown, worst day, costs, breadth, beta, invalid decisions) apply unchanged. Profit concentration (share of positive block return coming from the single best block) is scored continuously, not failed as a binary gate.

## 3. All-Weather Regime Gates (Crash / Rally / Chop) — THE decision model
Regimes are classified on 13-week basket blocks (`crash`: net `<= -15%` or drawdown `>= 35%` while net `< 0`; `rally`: net `>= +20%`; `chop`: intermediate sideways quarters). V64 grades these obligations jointly (aggregated), NOT as per-window unanimity:
- **Crash**: per-window drawdown `<= 10%`, worst day `>= -4%`, and no worse than the basket when the block net actually fell (`book_return >= basket_return` only when `basket_return < 0`; V-shaped blocks never demand participation).
- **Rally (R4 — path law)**: the grader computes, inside each rally window, the basket's **maximum run-up** from the window start and YOUR best mark-to-market inside that window. Participation means BOTH bars hold together: `best_mark / runup >= 0.25 x (book_window_vol / basket_window_vol)` AND `best_mark / runup >= 0.08` — in at least `round(2/3 × n)` of the `n` rally windows (e.g. 2 of 3: one soft miss does not fail the scorecard). If a phase contains fewer than `minimum_regime_windows = 3` rally windows the bar is statistically meaningless and **does not bind** there — the scorecard reports `underpowered` and only the hard ban applies. The hard per-window ban is UNCHANGED and endpoint-based: finishing a rally window more than 3% below where it started fails outright. Why path-based: on this tape the rally quarters are round-trips (deep intra-window drawdowns, violent recoveries); an endpoint-only bar would reward only books with intra-window foresight, and this tournament forbids requiring the future. Ride the leaders and de-risk into breaks — your best mark credits you even if the window later chops through you, as long as you end inside the 3% floor. Do NOT chase raw unscaled leverage: the absolute bar is a fraction of the realized up-leg, and the volatility-footprint floor below forbids ghost participation.
- **Chop**: beta-matched **alpha**, not an absolute carry bar: per window `book_return >= clamped_window_beta × basket_return - 1pp`, where `clamped_window_beta` is your realized window beta clamped to `±0.5` (you cannot bank an unbounded per-window regression), plus a hard large-loss floor (`book_return >= -5%`). Riding your beta-matched sleeve passes even in a rising chop; model decay is what fails. **Crash-like chop waiver**: if the basket path inside a chop window fell by `>= 15%` peak-to-trough (a V-shaped quarter), the alpha obligation is waived for that window — the worst-day cap forces any legal book to de-risk into such a slide, so only the `-5%` large-loss floor binds there. The waiver is always shown explicitly in your feedback.
- **Participation floor (whole phase)**: your realized daily volatility must be `>= 5%` of the basket's over each graded phase. A book that barely moves is illegal on this leg even if everything else is tidy — participation is an obligation, not an option.
- **Data law**: every phase needs your full daily return record. A scorecard that cannot run — missing days, coverage below `60%` of the phase calendar, or `not_run` — FAILS the phase gate outright; silence is not safety.

## 4. Certification, Stress Testing & Generalization Ranking
- **Mandatory 8-Shock Stress Suite**: Finalists must survive all 8 coherent shocks (`directional_gap`, `trend_reversal_whipsaw`, `correlation_concentration`, `adverse_funding`, `execution_liquidity`, `lifecycle_universe_exit`, `missing_stale_information`, `joint_shock_restart`) with drawdown/loss `<= 15%`. For `execution_liquidity` the drawdown ceiling is graded over the named episode window extended by a one-day lead-in and a seven-day unwind (clamped to the replayed period; the loss ceiling is still graded over the whole replay, and every other shock grades drawdown over the whole replay).
- **Unseen-Scenario Crisis Resilience (Local + Host Round Feedback)**: Every round's host feedback reports your strategy's performance across 19 deterministic synthetic unseen market conditions in five classes, built strictly from training data: event shocks (`synth_flash_crash_cascade`, `synth_single_name_implosion`, `synth_multi_name_cascade`, `synth_delisting_and_stale`, `synth_funding_squeeze`, `synth_real_episode_splice`), regime-length tapes (`synth_prolonged_bear`, `synth_grinding_altcoin_winter`, `synth_carry_unwind_stagflation`, `synth_mirrored_bear_tape`, `synth_deadcat_grind`), path structure (`synth_whipsaw_v_reversal`, `synth_extended_chop`, `synth_dominance_rotation`), market microstructure (`synth_liquidity_crunch_3x`), and generic scale/sign transforms (`synth_funding_compression`, `synth_correlation_spike`, `synth_vol_scaling_half`, `synth_vol_scaling_double`) — the last class is pure scale/rescaling of the tape (funding compressed to 20% in both signs; dispersion halved and doubled around a preserved expected return; correlation forced toward one common factor), so an edge that only pays under ONE volatility or funding regime is exposed there. V64 changes two things teams must design for: (1) victims, onsets and anchors are RE-DRAWN per team and per round, so surviving one memorized tape is not enough — the shape of the stress, not its identity, must be handled; (2) from round 3 each tape is run at a severity ladder (`1.0x` and `1.5x`), and the degradation slope across rungs feeds the process verdict — a book that collapses as conditions deepen fails crisis discipline even if it survives unit severity. Use `/work/kit/stress_lab.py --full --plateau` (and `--severity 1.5 --draw N`) during research. Remember: there is no performance ranking to game — crisis, plateau and self-test failures simply bar you from the sealed gate.
- **Mandatory Powered Signal Test**: Certification requires a field-adjusted (`alpha / 12`) `24`-block beta-neutralized alpha lower bound `> 0`, annualized risk-adjusted alpha `>= 2%/yr`, non-negative overall book return, AND non-negative alpha in down-market blocks.
- **Preflight**: Run BOTH `python /work/kit/check_lane.py /work/lane --family <your_family>` AND `python /work/kit/stress_lab.py /work/lane --full --plateau` before concluding every round.

## 5. V64 Generalization Laws (P1–P9)
The following law set is frozen BEFORE the field and is not tuned to rescue any specific book.
Development in prior editions showed that crisis-survival alone does not generalize; the laws
below state what V64 requires, evaluated only against YOUR OWN lane's published curves.

- **P1 Transparent fold validation**: there are no hidden folds. All five predeclared training
  folds ARE the validation layer; after-round feedback shows every fold leg (walk-forward,
  per-fold rows, gate failures). Fold scores never rank or select you: they are process gates
  (per-fold risk gates bind everywhere; the positive-fold fraction is advisory on the visible slice, binding on sealed replays). The exam is not the visible calendar's Sharpe —
  it is the sealed 104-week window past the wall, which no feedback ever touches.
- **P2 Mechanism registry**: every family maps to a declared economic mechanism with falsifiable
  attribution predictions (funding share, dispersion tercile, persistent-move share, rally share).
  At evaluation the organizer splits your realized P&L by funding sign, dispersion, liquidity and
  regime, and the book must match its declared mechanism's predictions or it FAILS certification —
  "positive but unattributable" is not generalization.
- **P3 Bear-signature teeth**: the crisis suite gained `synth_deadcat_grind` (failed-rally grinding
  bear built on the public 2022 sequence shape). Bear-signature tapes additionally report a 13-week
  BLOCK-SIGN fraction; one lucky block no longer carries a cadence of losses.
- **P4 Capacity curves (rank-only)**: your sealed-window book is re-run at participation-cap halvings
  (`1.0/0.5/0.25` of the 10%-of-3h-volume cap). Books that lose their edge when depth halves rank
  below books that keep it. Self-check: `python /work/kit/stress_lab.py /work/lane --full --capacity`.
- **P5 Materiality floor**: certification now requires annualized net return `>= 3%` on the
  transparent all-fold validation layer, in addition to the powered signal test. A statistically-significant flat book is not a strategy: safety without materiality is not alpha.
- **P6 Rally participation floor**: on the 4-tape synthetic rally suite (`synth_broad_momentum_rally`,
  `synth_v_reversal_rebound`, `synth_alt_season_rotation`, `synth_liquidity_refill_bull`) across a
  severity ladder, every rung whose basket gross upside is `>= +30%` must be captured at `>= 15%`
  NET of 2x costs. Self-check:
  `python /work/kit/stress_lab.py /work/lane --rally-curve synth_broad_momentum_rally --rally-curve synth_v_reversal_rebound --rally-curve synth_alt_season_rotation --rally-curve synth_liquidity_refill_bull --ladder 0.33 --ladder 1.0 --ladder 2.0 --json rally.json`.
  Defense-only books will pass the old crisis gates and fail this one.
- **P6 tier note (V64-A2)**: market-neutral-tier families (see §1) are automatically exempt from the P6 rally floor and report `waived_neutral_tier`. This costs nothing — materiality (P5) still binds; a neutral book must earn, it just must not go long. The separate declaration clause below is for a DIRECTIONAL-family book that voluntarily chooses defense, and it remains promotion-ineligible.
- **P6 sleeve clause**: you may declare `"capital_preservation_sleeve": true` in `configuration.json` (it counts toward your 5-parameter budget).
  The book is then exempt from the rally floor and materiality bar — but structurally INELIGIBLE for
  all-weather certification and paper promotion. Declaring low and behaving high (or the reverse)
  fails the P2 registry check; the declaration must match the attribution.
- **P9 Curve-first feedback**: after every round the host returns, per tape, your severity CURVE
  (net/capture/DD per rung) for both crisis and rally suites plus your capacity halvings — slopes,
  not just pass/fail checkboxes. Optimize the slope.
