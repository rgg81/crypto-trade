# V56 FREEZE RECEIPTS

Frozen 2026-12-16 (UTC). Organizer checkout: worktree `.worktrees/quant-portfolio-blind-top40-v56`,
branch `quant-portfolio-blind-top40-v56`, base `2d9a99b1`. No real orders or capital are authorized
by anything in this document; research authority is blind-field simulation only.

## Identities

| artifact | identity |
| --- | --- |
| design (frozen) | `52b6e6f2204a31ad640b46803b66395ed09477f1b9c3981782932343d9a1311b` |
| calibration binding (V56's own) | `2216a186b8929d2020e913ba06d420304097aba4b8c2813d60f388b2aec127f7` |
| statistical criteria | `76bff576d52db604a0459487a8ce36616e0f516918990d21814f55614addbcb2` |
| participant kit | `1a66a3022ad1a78d20e146d168d2416f94a5280597257d5986388bc290639ad2` (33 files) |
| toolchain record file | `93925d16…` (CLI codex 0.177.4 sha `3a06dba7…`, runtime_design `021c1115…`, lock `869cd338…`) |
| market data (shared, by reference) | generation `3766c1c651119b7e427e18929f693bf24bbe7b9dd8663edffbcca1015c32bbe0` |
| **release** | `47ca09fa2d8e2b87c2c519c0e3e2590b5bded248f2c04b720eb00cdb2544996a` |
| implementation | `08863d61299fc37493333efb109cf77664afec84a24e4a5c8a2ff92acb589cf0` |

Release path: `state/top40v56/52b6e6f2…/47ca09fa…/`. Evidence class: `retrospective_screening`
(see exposures ledger: holdout 2025-07-21..2026-07-20 and catchup 2026-07-27..2026-11-24 are blind to
participants but organizer-known and double-revealed; forward paper remains the only certification tier).

## Field contract

12 teams x 3 rounds x 5400 s active per round, models all token-plan `auto` (organizer token-economy
directive), per-round blind feedback via `tools/simple/after_round_v56.py` serialized on CPU 18,
`OMP/OPENBLAS/MKL/NUMEXPR=1`, bwrap jails (lane rw, kit ro, training mount clipped at
2024-07-08T00:00:00Z, isolated per-team HERMES homes; organizer checkout/store absent).
New in V56 design law: P1 nested research/sealed folds (5 research / 3 sealed of 8), mechanism
registry + P&L attribution (design.json `mechanism_registry`), P6 rally-participation floor
(minimum basket upside 0.30, capture 0.15, per class, sealed suite), P3 dead-cat block-sign law
(13-week blocks, >= 0.6 positive), P4 capacity curves and P5 materiality floor as rank inputs with
blocker law in final evaluation.

## Verification chain (2026-12-15/16 UTC)

1. `pytest tests/tournament/v56` -> **85/85** (teeth suite included).
2. Shared `tests/tournament/test_v8_source_review.py` -> 849 passed / 2 failed; the two failures are
   the pre-existing environmental bounding-probe timing pair, identical to V54/V53 records. t56sdk
   whitelist changes introduce no regressions.
3. `tools/calibrate_v56.py` -> V56-native plan/binding (criteria `76bff576…`, binding `2216a186…`).
   **Repair found en route:** the copied design still carried V54's binding hash `1a83f177…`;
   rebound `design.json` to V56's own binding. Criteria and statistical identities are invariant
   across the rebind (both exclude the calibration field — "a re-bind, never a paid re-run").
   New design `52b6e6f2…`; kit rebuilt `1a66a302…` (stage + private, deterministic, identical);
   runtime re-provisioned against the unchanged runtime identity receipt.
4. `tools/check_edition_v56.py` -> **GREEN** (design contract, family/scope alignment, two-layer
   risk smoke, synthetic conformance incl. round + paper cycle + append rehearsal, blind kit export
   + verify + audit, starter-lane `check_lane.py` canary). Repair found: conformance
   `fixture_design` folds lacked the P1 `layer` key (validator rejected the edition).
5. Routes: `data` PASSED (30 s), `software` PASSED (~13 min), `calibration` PASSED (33 s).
   `paper_route` / `independent_review` now raise explicit `NotImplementedError`: the V13-era
   route-qualification record machinery (`_verify_route`, PRODUCERS registry) was never carried
   into the V54/V55/V56 lineage — v54's field started on the same three routes + conformance;
   faking six receipts was refused. `native` requires an organizer-signed
   `top40-v56-authorization-v1` file (`--team` + `--authorization`); the None-crash was replaced
   with that explicit precondition message.
6. Gateway preflight: **PASS attempt 1** — token-plan `auto` streamed a live content delta with
   model-id echo (12/12 team slots share the auto route).
7. Kit audit: PASSED (no organizer material, no bytecode, manifest-exact file set).

## Stress-lab calibration evidence (shipped template canary)

- Rally tapes at severity 1.0: broad-momentum +48.4 %, v-reversal +49.3 %, alt-season +70.9 %,
  liquidity-refill +66.7 % gross basket; the shipped template captures >= 0.15 at 2x only on
  v_reversal — three of four classes fail the P6 floor => teeth are real.
- Dead-cat grinding-bear tape: template 13-week block-sign positive fraction 0.333 < 0.6 => P3
  block-sign law bites the honest-cadence case.
- Capacity halvings (1.0/0.5/0.25 depth): template flat (never binding at its book size) =>
  rank-only input, no false gate.

## Field launch

- Supervisor: systemd user unit `top40v56-field.service`
  (`run_v56_hermes_tournament.py --release <47ca09fa path> --concurrency 4`, Restart=always,
  MemoryHigh=40G/Max=48G, logs append to the release dir `field.log`).
- Field start authorized by the organizer (Roberto) in session on 2026-12-16: "i authorize the
  field start, don't wait for me." Prior freeze-chain authorization carried from the plan
  approval. Paper authority unchanged: no real orders, no capital.

## Post-field obligations (burned windows are one-shot)

- Holdout + catchup open ONCE via `tools/simple/holdout_field_v56.py --release … --phase …`;
  the tool derives the kit from this release manifest. Organizer-signed authorization file
  required at that stage (schema above, actions `start_v14_research`/sealed phases).
- Final report: `tools/simple/final_report_v56.py`; regime attribution panel per
  `mechanism_attribution` against the frozen registry; report period/costs/evidence class per law.
- Reflection brief for the next edition goes to `V56-REFLECTION-V57-BRIEF.md`… edition numbering is
  managed by the organizer; this checkout is v56.

## Paper desks (authorized 2026-12-17 by Roberto)
- Scope: team-12 r3 + team-11 r3, separate desks. No blend desk, no basket desk
  (the tool's derived equal-capital blend line is reporting only, not a desk).
- Paper binds release 1f37332a (impl 7a1b72ef; exposures re-bound; kit audit clean after
  organizer smoke __pycache__ residue was removed). Design 52b6e6f2, kit 1a66a302,
  generation 3766c1c6 unchanged.
- Bundles: team-12 21b8bcda1355, team-11 f72e65a286b1; seam 2026-11-24T00:00Z.
- Cycle 1 parity PASS both desks (seam equity, all pre-seam weeklies + fills identical).
  Forward 564h: team-12 +0.15%/DD 0.93% (80 fills), team-11 +0.14%/DD 0.90% (81 fills).
- Timer top40v56-paper.timer hourly :49 UTC (Mon 02:49 skip), CPU 18, Nice 19,
  desk-gate ExecCondition, PYTHONDONTWRITEBYTECODE=1. Paper authority: no real orders,
  no capital. Forward store extended additively (2026-11-24 -> present), sealed
  generation bytes untouched.

## Worktree cleanup (2026-12-17)
Superseded releases 47ca09fa/8f27885a/7cf20095 deleted after `diff -rq` proved every
evidence tree (simple/holdout/catchup/deep-dive/stage2) byte-identical to the copies under
paper-active release 1f37332a; unique field evidence (ledger, field.log, manifests,
team-01 2nd-measure JSONs) archived to private/archive/*.tar.gz (88 KB). Post-trim paper
cycle: parity PASS both desks, 567 h forward. 5.7 G -> 2.2 G.
