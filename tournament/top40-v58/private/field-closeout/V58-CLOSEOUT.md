# V58 closeout — blind field + sealed ladder (final, 2026-12-19)

Edition: top40-v58, release c13f8c6f… under design 3257c85b…, shared sealed generation
3766c1c6…. Costs: 1x = 5 bps fee + 2.5 bps slip; 2x doubled. Ends exclusive UTC.
Evidence class: retrospective_screening (disclosed fixed cross-edition benchmark;
participant blindness enforced; no participant saw any sealed tape). Classification:
IS -> holdout -> catchup -> (paper eligibility only via pass; none earned).

## Ladder results (12 teams x 3 rounds; best book per team carried forward)

IS field: 36/36 measured, 0/12 book-gate passes (V58-FIELD-IS-REPORT.md).
Universal dev-phase blockers: regime_scorecard 60/72 legs (28 rally + 25 chop window
failures), block_sign_reliability 31/72.

Signal test (deep-dive, development only): 1 certified signal — team-11 r3 trend
(+14.56%/yr ablation, positive CI floor; vol-matched +16.27%/yr, +16.66%/yr down-regime).
Authoritative P1 sealed-qualification ranking: team-11 > team-06 > team-03 > team-12 …

Holdout 2025-07-21T00:00Z -> 2026-07-20T00:00Z (one-shot): 0/12 pass (V58-HOLDOUT-REVEAL.log).
- team-11 r3 best: Sh 0.87 / 0.68 (2x), +5.9%, DD 4.8%; single blocker: net_ratio_ceiling.
- 11 books negative or flat; universal blockers: chop_carry@2026-04-20 (absolute floor in a
  falling chop block) + sign_test. Same structural wall as IS, replicated on unseen tape.
- Stage-2 ensemble: not_formed (1 certified leg < min_families=2); composite diagnostic only.

Catchup 2026-07-27T00:00Z -> 2026-11-24T00:00Z (one-shot): 0/12 FINAL pass (V58-CATCHUP-REVEAL.log).
- 4 books CLEARED the catchup PHASE gates: team-05 r3 (Sh 3.82/3.59), team-12 r3 (1.30/1.19),
  team-02 r2 (1.14/0.62), team-09 r1 (0.88/0.74).
- None reached final qualification: the ladder requires cumulative layers (holdout failed;
  signal certification inconclusive on exactly these books). Dominant catchup blocker flips to
  rally_vol_capture@2026-07-27 — the participation floor again, on a rally-shaped tape.

## What the edition proved

1. Teams were not the binding constraint. 36 blind books, real improvements round-over-round,
   one statistically-certified signal, yet 0/12 clears a gate set whose absolute-floor +
   per-window-unanimity combination has an effectively empty feasible set — identical failure
   signature on IS, holdout, AND catchup tapes (three different market regimes).
2. The catchup phase-gate "clears" (4 books) vs holdout/IS zero clears shows the wall scales
   with window count and regime mix, not book quality — quantifies the unanimity flaw.
3. team-11 r3 is a real alpha book held back by one declared-risk ceiling, and team-05 r3
   posts +3.8 Sharpe on the freshest tape. Under V59's fixed law (relative chop, aggregated
   rally, feasibility proof) this roster would have candidates.

## Windows status
Holdout and catchup: REVEALED and burned for V58 (registry updated at reveal). No paper
promotion, no blend, no capital. No re-measurement of sealed tapes under any identity change.

## Next
V59 design per private/V59-IMPROVEMENTS.md (I1 feasibility-before-freeze is the keystone:
V58's 36 books + these three tapes are its regression fixture — reference books must pass
where field books died, on the SAME windows, organizer-side, before any team is invited).
