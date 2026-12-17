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

## Adversarial pass 1 (delegated review) — findings and fixes

Verdict was BLOCK with 2 critical / 2 high / 4 medium / 4 low; all fixed:

- C1: draft design claimed `state=frozen` while inheriting V56's BURNED calendar and citing
  post-reveal knowledge. Fixed: design -> `state=draft`; new append-only registry
  `private/burned_windows.json`; `design.sealed_window_freshness()` gate WIRED INTO
  `prepare_release` and the reveal tool (real releases only; synthetic exempt). Registry +
  gate tests included.
- C2/H2: prior-edition outcome prose ("V54 closed with zero qualified books...", "V53: 36/36",
  "burned 2025-26 window", "V54 lesson" in lane feedback) was shipping in participant-visible
  artifacts. Fixed: all six surfaces rewritten to criteria-only prose; `after_round` now RAISES
  at emission on a leak match; `audit_v58_kit.py` EDITION regex generalized to any `V\d\d`
  except V58 and FORBIDDEN extended to v52..v57 + outcome tokens. Kit re-exported + audited
  clean with the hardened rules.
- H1/M2: reveal resume trusted cached files by existence only. Fixed: cached report.json must
  match current engine identity AND requested phase; artifact cache validates organizer_tools +
  design digests; stage-2 selection validates design digest; crashed partials are renamed
  `report.partial-<utc>` (never deleted) so measure()'s fresh-root rule still allows resume.
- M1: `prepare_release` could silently adopt a foreign-content directory without release.json;
  dead elif branch removed. Now: identical json resumes, different json raises, foreign files
  raise.
- M3: `ORGANIZER_TOOL_FILES` extended to the full organizer stack incl. the lane-feedback writer
  (`after_round_v58.py`), `final_report_v58.py`, `build_v58_release.py`, `audit_v58_kit.py`.
- M4: an INSUFFICIENT rally gate (curves present, no qualifying rung) now blocks certification —
  non-participation is exactly what the floor is for.
- L1: NaN captures are coerced to 0 credit (they previously poisoned min()/clip into full AUC).
- L2: the sealed field only accepts `formation=blind_stage2`; a composite_fallback is materialized
  as a diagnostic artifact but NEVER measured on sealed phases (independent of design flags).
- L3: `attribution_panel` accepts an explicit `window`; both call sites pass it (reveal = phase
  scope, dry run = development window), so P2 attributes the phase judged, and the shadow run is
  window-bounded by code, not convention. New `_as_utc` coerces naive/aware timestamps.

Suite after pass 1: 103 passed. Kit export/verify/audit clean (hardened rules). Draft design
correctly REFUSED by export until frozen.


## Adversarial pass 2 (deleg_e3ff8599) — fixed on top of pass 1

Pass 2 attacked the pass-1 fixes and found real holes; all closed:
registry-entry robustness + organizer-OBSERVED windows now also disqualify freshness (paper
forward ranges are not unseen confirmation); `load_release` recomputes the seal (no tamper/
bypass via evidence_class flips); resume compares like-for-like (sealed `binding.engine` bare
digest + design + tool + kit + training digests) with lawful STOP semantics instead of an
impossible equality and an illegal "re-measure" suggestion; sealed-phase evidence is computed
per PHASE window on both holdout and catchup; emission tripwires moved to the full composed
payload at every write/return site; kit audit patterns widened then de-false-positive'd;
no-family legs block under a configured registry. Suite: 110 passed; kit audited clean under
the new patterns.


## Adversarial pass 3 (deleg_88e41c5e) — fixed on top of pass 2

Pass 3 attacked the pass-2 guards and found them self-blocking the field: the team-id tripwire
hit every real feedback write (payload carries the lane's own id) and the repair-prompt guard
hit every structural fix cycle. Both now distinguish OWN vs FOREIGN ids (verified by executing
write_feedback and build_prompt with roster-shaped data). The registry pin that pass 2 "sealed"
was write-only; it is now enforced end-to-end (snapshot file + sealed digest + live-registry
containment at reveal), joined by a hash-chained seal ledger that rejects forged self-consistent
release.json files, and the `synthetic` flag moved inside the sealed identity. Reversed and
malformed registry entries raise; missing sealed phases raise. Suite: 116 passed; kit re-audited
clean under the widened doc-prose patterns; tamper vectors (snapshot rewrite, flag flip, forged
seal) each caught by executed probe, not by argument.


## Adversarial pass 4 (deleg_14a4d4b8) — fixed on top of pass 3

Pass 4 proved the pass-3 guards hold (own-vs-foreign, registry gates end-to-end through the real
CLI) and broke the seal machinery's edges instead: crash-residue snapshot files were counted as
"unreleased material" (killing I2 resume — now whitelisted as our own partial seal); a forked or
torn ledger line locked out EVERY load_release (now flock-serialized, prefix-intact semantics,
self-repairing tail); the registry pin had a mid-seal TOCTOU (now digest-verified before writing);
the synthetic flag waived BOTH gates unconditionally (now only for FIXTURE generations — canaries
over registry-listed real data are refused); the ledger's advertised forgery resistance was
overclaimed (OPERATIONS now: accident-detecting, external git witness is the proof); audit catches
lowercase edition prose inside .py too ("v56 holdout" — without the v30 variable false positive);
guards widened to team id shapes (case/space/3-digit) and organizer filesystem paths. The edition
preflight `check_edition_v58.py` was itself red (asserted the old min_families=3) — corrected to
the V58 law (2) and executed to GREEN. Suite: 121 passed; kit re-audited clean.

## Organizer decision 2026-12-17 — fixed cross-edition division

User directive: keep the SAME data division as previous editions ("don't change it"); the law is
"don't cheat or leak data — let the teams build their strategies without knowing the future data".
Implementation: `calendar.reuse_disclosure` (policy fixed_cross_edition_benchmark) in design.json;
`sealed_window_authority` honours it (undisclosed reuse of registry windows still refuses, and a
canary over a registry generation still raises); `validate_design` refuses any evidence class
above retrospective_screening under a disclosure; the reveal tool evaluates authority against the
release's registry snapshot so forward observation between seal and reveal cannot void a legal
seal. Suite: 124 passed; check-edition-v58 GREEN. Field meaning: V58 books are graded blind on the
known-hard 2025-26 tape (same ruler as V55/V56/V57 — results are edition-comparable), never as
"unseen confirmation".
