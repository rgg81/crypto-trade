# V56 — sealed-window reveal (holdout + catchup), 2026-12-17

Period: holdout 2025-07-21T00:00Z → 2026-07-20T00:00Z (exclusive end, 364 d measured);
catchup 2026-07-27T00:00Z → 2026-11-24T00:00Z (exclusive end, ~120 d). Costs: engine
booked 1.0x baseline + 2.0x stress ladder. Evidence class: retrospective screening on a
generation the organizer has now revealed twice (V54, V56) — NEVER fresh confirmation;
forward paper remains the only certification tier.

## Identities and the implementation-delta chain
| stage | release | implementation | note |
|---|---|---|---|
| field + holdout | 47ca09fa | 08863d61 | frozen at field start 2026-12-16T00:00Z |
| catchup attempt (ledger refused) | 8f27885a | d746ae3a | after attribution fix 3b13ea62 (W-offset) |
| catchup final | 7cf20095 | 7a1b72ef | after fix 3d1a67a2 (RegimeWindow attrs) |

Design 52b6e6f2…, kit 1a66a302…, calibration binding 2216a186…, criteria 76bff576…,
generation 3766c1c6… — all INVARIANT across the chain. The only src delta between
47ca09fa and 7cf20095 is `mechanism_attribution.py` (organizer reporting/analysis; not an
engine decision path; `git diff --stat` one file). Both fixes were proven offline on real
data before any further window measurement (85 tests green; full `_v56_artifacts` smoke
SMOKE-OK on team-01's existing lane).

## Measurement accounting (disclosed)
- team-01 catchup: measured 3x total (attempt-1 pre-fix [artifacts deleted during cleanup],
  attempt-3 under 8f27885a [crash after measure], final under 7cf20095). Engine is
  deterministic; identical inputs and decision code.
- All other books: holdout measured once (47ca09fa), catchup measured once (7cf20095).
- The V10 ledger guard correctly refused to open the field ledger under a changed tree —
  frozen-identity immutability operating as designed.

## Basket context (equal-weight perpetual basket, engine-booked)
- holdout: −64.7%, DD −67.3%, Sh −1.02
- catchup: +9.1%, DD −38.8% (whipsaw recovery), Sh +0.61

## Holdout (2025-07-21 → 2026-07-20)
| team | r | family | ret | Sh | gate fails |
|---|---|---|---|---|---|
| **team-12** | r3 | neutral_relative_value | **+9.7%** | **+1.29** | **0 — PASS** |
| team-11 | r3 | trend | +4.9% | +1.05 | 2 (crisis_fold, holdout gate) |
| team-08 | r3 | carry | +3.9% | +0.42 | 7 |
| team-05 | r2 | convex_vol_breakout | −1.9% | −0.31 | 6 |
| team-07 | r1 | neutral RV | −2.1% | −0.76 | 7 |
| team-01 | r1 | trend | −3.8% | −0.90 | 7 |
| team-10 | r2 | convex_vol_breakout | −6.1% | −0.91 | 11 |
| team-06 | r2 | trend | −8.7% | −1.02 | 8 |
| team-02 | r3 | neutral RV | −8.1% | −1.83 | 3 |
| team-09 | r2 | regime_gated_MR | −1.8% | −1.96 | 7 |
| team-03 | r2 | carry | −3.0% | −3.30 | 6 |
| team-04 | r2 | regime_gated_MR | 0.0% | nan | invalid (degenerate) |

First book in the V5x lineage to pass a sealed holdout, in a −65% basket window:
team-12 r3, +9.7%/Sh 1.29, beta ≈ 0.02. Note team-02 (the other IS passer) failed —
IS pass ≠ forward transfer.

## Catchup (2026-07-27 → 2026-11-24)
0/12 clear the catchup gate. Best-placed: team-12 (exactly 1 gate fail), team-03
(Sh 1.78 but 8 structural fails), team-12 margin: −0.8% / Sh −0.52 / DD 4.7% while the
basket ground +9.1% — the bear-survivor did not participate in the whipsaw rally.

Final-law ranking (v56-ranking.json): all 12 verdict=inconclusive, certified=false.
Universal blockers: rally_participation (12/12) and mechanism_consistency (9/12).
Stage-2 blind ensemble: did not meet min_families (1/3) → no qualified ensemble.
team-12 certification panel: annual_excess +10.5% (vol-matched +11.5%), SE 0.00016,
CI lower bound −0.00036 → below significance threshold (critical value 2.90, df 22) ⇒
inconclusive, not disproven — the honest label for 8 months of data.

## What V56 proved vs V54
1. The generalization gates have teeth AND the field can react: 2/12 IS (vs 0/12), 1/12
   holdout (vs 0/12). The rally floor separated near-misses (team-11 IS Sh +1.52) from
   passes exactly as designed.
2. rally_participation is the binding constraint for every book, in every window — the
   one persistent, structural finding. Books defend; they do not re-risk into rallies.
3. The ledger/release identity chain caught organizer code drift mid-disclosure and
   forced an honest rebuild rather than a silent in-place patch.
4. Two organizer-tool crashes (never executed on real data by the test suite) burned an
   extra measurement for team-01; offline end-to-end smokes on real artifacts are now the
   mandatory pre-launch gate for any new organizer analysis module.

## Recommendation (organizer decision rests with Roberto)
- Forward paper desk for team-12 r3 (the only book to pass a sealed window) plus its
  holdout-era basket-relative benchmark; paper is now the only tier that can certify.
- No holdout/catchup reruns; both windows are burned for V56 (disclosed in exposures.json).
- V57 brief inputs: rally participation as first-class objective (not just floor), a
  re-risk ladder inside the kit self-check, and organizer-tool smoke law above.
