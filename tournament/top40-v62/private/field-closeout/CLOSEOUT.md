# V62 field closeout — 2026-12-22 (UTC)

Design `422b1507a226ecec…` · release `42ebee91c8354500…` · data generation
`3766c1c651119b7e…` (sealed, shared by reference). Costs: 1x base + 2x stress, fees+funding
per frozen engine. Evidence class: retrospective screening (IS) → sealed confirmation (holdout).
Periods: IS = development folds per frozen design; holdout = 2025-07-21T00:00Z → 2026-07-20T00:00Z
(exclusive end); catchup = no entrants; paper = no desk. Machine tables: `closeout.json` (built
from record + field.json keys, never from stdout).

## Classification result

| stage | entrants | passes |
|---|---|---|
| IS ladder (36 rounds, 12 teams × 3) | 36 | 2 rounds → **team-03 r3 (carry)**, **team-09 r3 (rgmr)** |
| holdout (sealed 12m) | 2 | **0** |
| catchup | 0 | — |
| paper desk | 0 | — |

First edition since the regime-scorecard law with a passing IS field. The ladder is now both
satisfiable and biting: 2/36 passes, and every gate type produced failures (no vacuous gate).

## IS field (best Sharpe per round, all honest)

| team | family | r1 | r2 | r3 |
|---|---|---|---|---|
| team-01 | trend | +0.41 | +0.06 | −0.58 |
| team-02 | neutral_relative_value | +0.39 | **+1.70** | +1.22 |
| team-03 | carry | −0.02 | +0.89 | **pass +1.16** |
| team-04 | regime_gated_mean_reversion | +1.39 | +0.90 | +0.88 |
| team-05 | convex_vol_breakout | +0.45 | +0.50 | +0.77 |
| team-06 | trend | +0.60 | +1.27 | +0.68 |
| team-07 | neutral_relative_value | +1.13 | +0.76 | +0.83 |
| team-08 | carry | +1.16 | +0.80 | +0.73 |
| team-09 | regime_gated_mean_reversion | +0.67 | +1.32 | **pass +1.17** |
| team-10 | convex_vol_breakout | +0.67 | +0.98 | +1.07 |
| team-11 | trend | +0.48 | +0.14 | +0.91 |
| team-12 | neutral_relative_value | +0.94 | +0.40 | +0.74 |

Feedback worked inside IS: the two qualifiers climbed monotonically (team-03 −0.02→+0.89→+1.16;
team-09 +0.67→+1.32→+1.17). What killed the rest (first-failure tally over 25 early-logged
rounds): `all_fold_risk_activity_costs` ×13, dev-ladder gaps ×12, `crisis_fold_resilience` ×7 —
cost discipline at 2x is the dominant IS constraint, as designed by ruling B. B1's parameter cap
bit live (team-07 attempt 1 refused: 6>5 tunables, repaired in window).

## Holdout panel (sealed)

| team | dev Sh | holdout Sh | annual excess | beta | forward decay | blockers |
|---|---|---|---|---|---|---|
| team-03 | +0.88 | **−1.03** | −6.78%/yr | −0.015 | 1.91 | materiality, mechanism_consistency |
| team-09 | +0.71 | **+0.14** | −4.38%/yr | −0.062 | 0.57 | mechanism_consistency (materiality waived_sleeve) |

Both books cost-honest, crisis-proof, beta-neutral, structurally clean — and flat-to-negative
alpha on the unseen year. team-03 is a textbook regime flip (carry earned on dev regimes, paid
through the reversal); team-09 is the more informative corpse: it kept *some* edge (0.14) but
failed mechanism consistency — the regime gate's dev-era behavior did not repeat.

## Research verdict (the one the edition was funded for)

The binding constraint moved from **gate unsatisfiability** (V58 0/12, V61 0/12 in IS — the field
died before the sealed window could say anything) to **generalization collapse at the sealed
window** (V62 2/12 IS → 0/2 holdout). The ladder now measures exactly the right thing; the models
are the limit. Do not touch the gates to make failures pass — that would destroy the only clean
signal we have. Next gains must come from research-side structure: regime-shift exposure in dev
folds, mechanism-consistency surfaced during IS feedback, and better priors — not more certificates.

## Organizer faults this run (kit debt, in order of cost)

1. **Calibration binding burned the field twice** (faults #1–#2: V61-copy refused; then stale
   after the roster law). Law exists (any design edit ⇒ recalibrate+recertify+rekit) but it is
   human-enforced. Fix: release build should detect identity drift and auto-rebind or refuse
   with a named clause (deferred `diag` patch, src/**).
2. **Harness fork bug reached live measurement** (`sleeve_family` omitted in the field's
   measure() fork; unit tests called `evaluate_numerical` directly so 171 stayed green). Fix:
   e2e test must exercise the exact fork entrypoint the field uses.
3. **`deep_dive.select_candidates` latent fork bug** only executed when a field had passing
   books — V61's 0/12 never ran the line. Fix: kit tests must include a synthetic PASS field
   that walks reveal→selection end to end (74710d22).
4. **Roster law conflict**: B4 (model diversity) was overridden mid-flight by the standing
   uniform-`auto` law; two design edits, one re-calibration, one field stop. Law now enforced in
   `validate_design` (cdba3c9a) so no edition can ship concrete rosters again.
5. **Lifetime gateway breaker** would have stopped the field on two unrelated blips; replaced by
   windowed breaker + same-round full-clock retry (no team round burned).
6. Fast-launch doctrine held: launched the same day as certification; 36 rounds in ~38 h with
   four infra faults, zero data-safety incidents. Keep-set is right — do not regress to
   validation theatre.

## Windows burned

Holdout 2025-07-21→2026-07-20 consumed for the V62 books (`burned_windows.json`). V63 design must
start from what sealed span remains — check before freezing criteria.
