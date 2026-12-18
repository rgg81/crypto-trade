# V59 improvement brief — written from V58 field evidence (2026-12-18)

Evidence base: V58 IS field, 36/36 receipts, 0/12 books passed the frozen gate set
(`private/field-closeout/V58-FIELD-IS-REPORT.md`, commit 22d559d4). Same structural wall as
V56 catchup (0/12). This is a diagnosis of the ORGANIZER LAW, not of the teams.

## What the field proved

1. The delivery loop works. feedback.md/feedback.json were written for every r2/r3 lane
   (36/36 receipts; pass-5 host-path guard fix verified live) and name the failing obligations
   with thresholds and repair hints ("Rally failure: vol-scaled rally participation is below
   25% or return is negative"; "Chop failure: negative net return in sideways markets").
   Teams responded round-over-round (team-05 folds 5/8 -> 8/8; team-04 Sharpe 0.51 -> 1.13).
   Silence/leakage is NOT the cause of 0/12.

2. The scorecard is structurally near-unsatisfiable on the fixed development tape:
   - Failed window counts (cost-1.0, dev phase): 28 rally + 25 chop window failures across
     the books; per-check, `regime_scorecard` failed 60/72 phase-cost legs,
     `block_sign_reliability` 31/72; every other check >=94% pass.
   - Chop: `chop_min_carry: 0.0` demands book return >= 0% ABSOLUTE in EVERY chop window.
     The 2024-07-15 chop window basket fell -3.97%; books beating the basket by +3.5pp
     (e.g. team-02 r1: -0.46% vs -3.97%) failed. This is the V53 sin ("tested the market,
     not the model") reintroduced on the chop side, contradicting the scorecard's own docstring.
   - Rally: EVERY rally window must have vol-scaled capture >= 0.25 AND non-negative return,
     while the same phase caps |beta| <= 0.5, |net| <= 0.45, |net|/gross <= 0.5.
     Failing captures peaked at 0.232 against the 0.25 bar (median -0.072) — books died
     by 1.8 points with zero per-window tolerance.
   - The combination is a logical trap: passing all chop windows wants cash/flat,
     passing rally capture wants long participation, on the same path. Per-window unanimity
     (AND over all windows, no aggregation) makes the feasible set effectively empty.
   - Stacked requirements compound: sign test (>=60% of 13-week blocks positive net),
     CI lower bounds, `crisis_fold_resilience`, all-gates-AND qualification.

3. Feedback semantics != gate semantics. The regime table teams see is a RELATIVE-alpha
   model (mean_alpha per regime) whose per-window pass verdicts can disagree with the
   organizer's ABSOLUTE gates (e.g. a chop window shown "pass" to the team while the gate
   failed `chop_carry` on absolute return). Teams partly optimize against a different
   rulebook than the one grading them.

## Fixes for V59 (design law, frozen only after proof)

I1 — FEASIBILITY GATE BEFORE FREEZE (the missing step in every edition so far).
   Build reference policy books organizer-side: (a) flat/cash, (b) capped-long beta=0.5
   basket follower, (c) regime-switching follower (long in rally, cash in falling chop,
   hedge in crash), all respecting the exposure/turnover/DD caps. Run every reference book
   through the FULL frozen gate set on development + one stress pass. If no reference book
   passes, the edition is NOT launchable: recalibrate at organizer level, never mid-field.
   Ships as `tools/feasibility_v59.py` + a hard `check_edition_v59` requirement + unit test.

I2 — CHOP OBLIGATION BECOMES BASKET-RELATIVE.
   Replace absolute `chop_min_carry >= 0` with: book return >= basket return − epsilon
   (vol-matched), i.e. judge the model against the tape it faced. Preserve an absolute loss
   floor only for large misses (e.g. book must not lose more than X% in any chop window).

I3 — RALLY PARTICIPATION STAYS, AGGREGATED.
   Keep vol-scaled participation (V56 proved it is earnable: team-12 holdout pass) but
   grade it per-regime, not per-window unanimity: e.g. >= 2/3 of rally windows at
   capture >= 0.25, plus a hard ban only on big negative returns in rally (> loss budget).
   Calibrate the bar against the I1 reference books so it sits inside the physically
   achievable envelope under the beta/net caps.

I4 — FEEDBACK = GATE, ONE CODE PATH.
   Participant feedback must render the organizer's exact per-window obligation table
   (same function, same names, same numbers, own lane only), replacing the parallel
   relative-alpha model. Gate-name/threshold mismatches become test failures.

I5 — PUBLISH THE ENVELOPE TO TEAMS.
   Round prompt states the feasibility envelope derived from I1: max rally capture and min
   chop performance achievable under |beta| <= cap, |net| <= cap, 2x costs — so teams
   optimize inside what the caps allow, not against a phantom absolute bar.

I6 — GOVERNANCE.
   V58's field result stands as measured (frozen criteria; no regrade of the same windows).
   These fixes are applied to V59 BEFORE its freeze; the V58 36 books + window tables are
   the regression fixture for I1 (the reference books must pass where field books died).
   Do not weaken the hard floors that V56/V58 showed to be meaningful (DD, worst-day,
   cost, survival, sign reliability) — the defect is the absolute+unanimity combination,
   not the existence of regime obligations.

## Stage order after this closeout (V58, under frozen law)

deep_dive ranking -> stage-2 ensemble candidates (synthetic formation labels) ->
holdout reveal (one-shot, sealed) -> catchup reveal (one-shot, sealed, only what holdout
left alive) -> closeout report. Zero expected qualifications under the frozen gates;
the reveals remain valuable as the OOS confirmation that the gates, not the teams,
were the binding constraint — and as I1's evidence base for V59.
