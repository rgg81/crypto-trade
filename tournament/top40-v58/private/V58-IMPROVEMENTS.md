# V58 — improvements implemented from the V56 reflection

Base: branch `quant-portfolio-blind-top40-v58` from V56 closeout `b9626a9d`.
Namespace `v58` copied from the mature V56 engine, then the reflection brief was implemented.
Nothing here opens or shortens a sealed window; the classification ladder IS -> holdout ->
catchup -> paper is unchanged and no direct-to-paper route exists.

## Implemented

I1 Engine/tool identity split (the V56 "binding changed" incident; AMENDED by adversarial
review: the first draft excluded `mechanism_attribution.py` from the engine digest — rejected,
because that module feeds the mechanism_consistency gate and gate inputs must not be excludable).
- Engine digest = every src module (unchanged coverage), so gate-relevant fixes still re-seal.
- `organizer_tools_digest()` seals the organizer tool stack (`ORGANIZER_TOOL_FILES` under
  `tools/`). It is deliberately NOT in the release binding or ledger context: a tool-only fix
  never invalidates sealed measurements, and never masquerades as an engine change either.
- Every reveal artifact stamps the tool digest (`v58-artifacts.json`, dry-run/proof outputs).
- Tests: `test_gate_input_code_is_never_excludable_from_engine_digest`,
  `test_release_binding_is_tool_invariant`.

I2 Idempotent release build
- `release.py prepare_release`: same identity + identical `release.json` resumes; different
  payload under the same path fails loudly; partial dirs rebuild.

I3 Supervisor self-termination
- Root cause was the V56 unit's `Restart=always`. Law recorded in `private/OPERATIONS.md`:
  field units use `Restart=on-failure`; supervisor already exits 0 (complete) / 3 (breaker).

I4 Reveal-time throughput + determinism
- `holdout_field_v58.py`: `--jobs N` fans books out to child processes (`--prefetch-team`),
  finished `report.json` and `v58-artifacts.json` are reused -> re-running the same command
  resumes mid-phase; child failures fail loudly with log paths.
- `--determinism-proof TEAM`: measures one lane twice on the visible DEVELOPMENT phase and
  byte-compares (no sealed bytes consumed). Must pass before opening any sealed window.

I5 Rally participation becomes scored, floor stays hard
- `final_evaluation._rally_check`: continuous `rally_capture_auc` in [0,1] (credit saturates at
  the floor; the floor remains a certification blocker).
- `evaluate_book`: `score_weight` (frozen in design, published in RULES.json) subtracts
  `w*(1-AUC)` from below-floor books only; sleeves untouched; blockers unchanged.
- `stress_lab.judge_rally`: own-lane `gap_to_floor` in the kit self-check report (no sealed or
  organizer-side data reaches participants).
- Draft design: `rally_participation.score_weight = 0.6`.

I6 Ensemble reachability + honest labeling
- `ensemble.py`: artifact now carries `formation` = `blind_stage2` | `composite_fallback`
  (labeled organizer diagnostic, never qualified) | `not_formed`.
- Draft design: `min_families: 3 -> 2` (a 12-team field that produces one qualified family
  cannot form a 3-family ensemble) + `allow_family_shortfall_composite: true`.
- Two V56-era ensemble tests now pin `min_families=3` explicitly instead of inheriting the draft.

I7 Shadow dry run of the sealed-window tool stack
- `holdout_field_v58.py --dry-run-artifacts [--dry-run-teams 3]`: runs the full P2/P4/P6
  artifact stack on organizer-side IS artifacts over the DEVELOPMENT window, read-only, writing
  only under `out/_dryrun`; output never participant-visible. Required by `private/OPERATIONS.md`
  before any V58 reveal.
- Regression tests for both V56 crash classes: hourly-index Monday bucketing (pandas >= 2.2
  W-offset refusal) and RegimeWindow attribute access.

Public criteria
- `policy.public_rules` now publishes `generalization_public` (decay weight, rally floors +
  score_weight, stage-2 ensemble policy) so ranking criteria ship with the kit RULES.json.
- Kit export/verify/audited smoke PASSED with the new rules (33-file class manifest, no
  organizer material, no bytecode).

## Verification

- `pytest tests/tournament/v58 -q`: 96 passed (85 migrated V56-class suite + 11 new
  edition-law tests).
- Kit export + verify + audit on the draft design: PASS.
- `holdout_field_v58.py --help` exposes the new switches.

## Before the field (freeze TODO — user authorizes stage transitions)

- Choose FRESH unburned holdout/catchup windows (the draft calendar still carries the burned
  V56 windows) and seal them in the shared generation; run `tools/calibrate_v58.py`, rebind
  `design.json`, rebuild kits, `check_edition_v58`, provision runtime, receipts.
- Determinism proof + shadow dry run per `private/OPERATIONS.md` before any reveal.
