# V36 design: building generic models

Status: DRAFT for freeze. Implements the seven priorities from the V27 reflection
(`tournament/top40-v16/NEXT-EDITION.md` §3). V27 proved the machinery measures generalization honestly
and that rewarding development fit makes teams overfit development. V36 rewards and *trains*
generalization during research. Every value below is a starting point to freeze before the field, never
tuned to make a favourite book pass.

## The problem being fixed

V27: 7 books passed development gates; 5 went negative on the unseen holdout; the 2 that stayed
positive (06, 08) were statistically indistinguishable from zero and decayed by catch-up. All seven
were parameterizations of one momentum+carry mechanism. No book generalized.

## Improvement 1 — walk-forward regime feedback during research

Module: `v36/walkforward.py`. The frozen regime split (crash/rally/chop from the basket path) is applied
to the current lane book *during* research, and the team receives per-regime verdicts + alpha + a repair
hint naming the worst regime. The regime gate becomes a training signal, not a final judge. The team
must see its crash failure and repair it before the round closes.

Design rule: research feedback uses the same *frozen split* as the final gate, but ONLY the
research-visible portion (windows ending at or before the development end). `visible_end` is a required
argument and the filter is fail-closed: a window that reaches into the holdout/catch-up is never shown
during research. Showing a team its holdout regime performance while it can still tune would destroy
the unseen confirmation — this is the critical leak the adversarial review caught. Feedback is
informational during research; the final gate still decides eligibility on the full frozen split.

## Improvement 2 — generalization scoring

Module: `v36/generalization.py` (`generalization_score`, `rank_books`). Rank by the worst-regime mean
alpha minus a forward-decay penalty:

    score = worst_regime_mean_sharpe - decay_weight * max(0, devSharpe - holdSharpe [+ holdSharpe - catchSharpe])

- Both terms are in Sharpe units (the adversarial review caught that mixing return-scale alpha with
  Sharpe-scale decay let the penalty dominate any alpha, collapsing the ranking to "least decay").
- `decay_weight` starting point 0.5 (freeze before the field).
- Books with no regime evidence rank last. Ties break on smaller decay, then higher worst-regime alpha.
- A book brilliant in one window and dead in the next must not outrank a modest-but-robust book.

## Improvement 3 — strategy-family diversity

Module: `v36/templates.py`. Five economically distinct families: carry, mean_reversion, trend,
vol_premium, neutral_relative_value. Balanced round-robin assignment fixed for the edition; the field
must represent every mechanism (`diversity_check`). With 12 teams / 5 families each mechanism appears at
least twice, so a crash that kills one family does not kill the field. A team refines its mechanism; it
does not switch to whichever family fit development.

## Improvement 4 — mandatory pooled signal test for certification

Module: `v36/signal_test.py`. A book is a *strategy* only if `pooled_signal_test` certifies it: the
grouped-mean t-test lower bound of the daily excess return over the basket is > 0, with per-comparison
alpha divided by the field denominator, AND the annualized mean excess reaches a materiality floor
`min_annual_excess` (starting point 0.02 = 2%/yr). The floor closes the adversarial gap where a
tiny-but-consistent edge was statistically "certified" yet economically negligible — the V27 "edge too
small to be reliable" failure. Verdicts: certified / inconclusive / evidence against. Passing the
account gates is necessary, not sufficient. The organizer runs this on each best book; a winner must be
`certified`. scipy is a hard dependency (the earlier normal-lookup fallback mis-set the field-adjusted
critical value and is removed).

## Improvement 5 — structural anti-overfitting

Module: `v36/anti_overfit.py`. Admission checks before a book is ranked:
- `max_tunable_params` cap (starting point 8) on configuration degrees of freedom;
- a registered `economic_prior` (name the mechanism, >=20 chars) and an `ablation` design
  (`removes`, `prediction`);
- a confirming ablation: removing the mechanism must reduce the effect to <=
  `min_ablation_effect_fraction` (starting point 0.5) of the main effect, proving the mechanism pays.

## Improvement 6 — per-regime alpha versus the basket

Module: `v36/generalization.py` (`per_regime_metrics`, `regime_alpha_summary`). Judge what the book adds
over holding the market in each regime (alpha = book_return - basket_return), not rally-inflated absolute
Sharpe. Report worst-window and mean alpha per regime so one bad window is visible. Every report prints
the regime table side by side, never a blended Sharpe.

## Improvement 7 — robustness-first research clock

Design (research_budget). Rebalance the active clock away from re-fitting development toward
out-of-sample robustness. Starting allocation of the per-round active budget:
- <= 40% developing/iterating the candidate on the training/development fold;
- >= 40% on robustness: walk-forward regime folds, doubled-cost runs, and the declared falsifier;
- <= 20% on the optional host engine replay / signal test.

The host enforces a minimum robustness spend before a round can close with a candidate: a book with no
out-of-sample fold evidence is returned for more robustness work, not accepted. The exact split and the
minimum are frozen before the field. The intent: the hour is spent proving the book survives, not
polishing the number that fit the visible window.

## What stays from V27

The regime split + risk budget (replacing hard neutrality), the mandatory round-end measurement (every
round produces a scored book), the shared-data repository (read by generation id, no per-edition copies),
the blind-start isolation, and the freeze-before-feedback discipline. V36 adds the generalization
training signal and the certification bar on top.

## Known statistical limitation (carried, not tuned away)

The calibration's book-gate field-level false-positive is 6.45% under iid nulls but 11.9% under the
heavy-tailed common-shock (left-tail) generator, against a 7.5% bound. Root cause: the grouped-t and
bootstrap per-candidate bounds are not robust to heavy tails, and with 12 correlated candidates the
field-level "any passes" inflates. This is identical in the V27 frozen calibration (61/512) — it is a
property of the inference, not a V36 regression. A Bonferroni correction (alpha/12) on the book gates
would control it but raises the smallest certifiable effect to ~5-6%/yr, rejecting every real book, so
it is NOT applied. The mitigation is that winner selection does not rest on the book gates: the
organizer deep-dive signal test certifies a winner only with a statistically significant, economically
material (>=2%/yr) excess over a risk-matched control with the signal removed, across a positive-fold
fraction. That certification is the robust gate; the book-gate left-tail limitation is disclosed here.

## Launch-prep still required (not launch authority)

- Calibrate the crash drawdown/worst-day budget and rally-capture fraction on the actual basket windows;
  freeze the risk budget, decay_weight, overfit budget, and clock split before the field.
- Wire walk-forward feedback into the research loop and the robustness-minimum into round closure.
  The wiring MUST pass the design's development end as `visible_end` — the filter trusts the caller's
  boundary, so passing the catch-up end would re-open the holdout leak (adversarial follow-up). Add a
  test/assertion at the wiring site that `visible_end == calendar.development.end`.
- Build the five family templates as participant strategy files; run the organizer signal test on the
  best books; qualify V36's own identities/routes. None of this is launch authority yet.