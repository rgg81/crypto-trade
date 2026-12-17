# V58 organizer operations law

Derived from the V56 closeout (see `../top40-v56/private/V56-REFLECTION-V57-BRIEF.md`,
amended by organizer directive 2026-12-17). This file is organizer-side only; it never
ships in a kit and never reaches a participant lane.

## Standing law (non-negotiable)

1. Real Binance data; teams start blind; no data leakage ever.
2. Sealed windows (holdout, catchup) are opened once, by explicit user authorization, and are
   then burned. Never shorten, skip, retune, or re-open them. Nothing window-derived or
   organizer-side reaches a participant: own-lane curves against published criteria only.
3. Classification ladder stays complete: IS -> holdout -> catchup -> paper. No direct-to-paper
   route exists in this codebase and none may be added.
4. Budget law: 3 rounds x 5400 active seconds per team; paper = no real orders, no capital.

## Freeze TODO before the field opens

- The draft `design.json` still carries the V56 (BURNED) holdout/catchup calendar and the V54-era
  calibration binding. At freeze time: choose FRESH unburned sealed windows, seal them in the
  shared generation, run `tools/calibrate_v58.py`, rebind `generalization.calibration_identity`,
  then freeze and record identities in `private/V58-FREEZE-RECEIPTS.md`.
- `public_rules` must carry the rally score_weight and ensemble formation policy so the ranking
  criteria are published with the floor (participating books may be ranked below the floor).

## I2/I1 release identity discipline (amended after adversarial review)

- Every src module — including `v58/mechanism_attribution.py` — stays INSIDE the engine digest:
  it computes gate inputs (`mechanism_consistency`), so it must never be excludable. A fix there
  re-identifies the engine and MUST be rebuilt + disclosed (V56 chain: 08863d61 -> d746ae3a ->
  7a1b72ef was correct discipline, just under-documented at the time).
- `organizer_tools_digest()` covers the organizer TOOL stack (reveal/report scripts under
  `tools/`). It is NOT part of the release binding or ledger context — tool fixes never
  invalidate sealed measurements — and IS stamped into every artifact the tools produce
  (`v58-artifacts.json`, `_dryrun/artifacts-ok.json`). Tool changes are disclosed, not hidden.
- `ORGANIZER_TOOL_FILES` additions require a justification that the tool never runs in a lane.
- `prepare_release` is idempotent: identical identity + identical release.json resumes; a
  different payload under the same identity path fails loudly. Never delete a sealed release.

## I3 field supervisor units

- `Restart=on-failure` (NOT `always`): the supervisor exits 0 on completion and 3 on gateway
  breaker; `always` makes it idle-loop forever after the field ends (V56 incident).
- Stdout/stderr append to the release-dir `field.log`; stop+disable the unit the moment
  36/36 rounds are recorded, and verify with `systemctl --user is-active` before deleting state.

## I4 reveal-time operations

- Parallelize sealed-window measurement: `holdout_field_v58.py --jobs 3` (child processes,
  one book each; finished `report.json` and `v58-artifacts.json` are reused, so re-running
  the exact command resumes mid-phase).
- Determinism proof BEFORE opening any sealed window:
  `holdout_field_v58.py --determinism-proof team-XX --phase holdout --out <scratch>` —
  it measures the lane twice on the visible DEVELOPMENT phase and byte-compares. Must PASS.

## I7 shadow dry run BEFORE the reveal (mandatory)

- `holdout_field_v58.py --dry-run-artifacts [--dry-run-teams 3]` runs the full P2/P4/P6
  artifact stack (attribution panel, rally tapes, capacity) on organizer-side IS artifacts
  over the DEVELOPMENT window, read-only, writing only under `out/_dryrun`. It must print
  `SHADOW DRY RUN OK` before any sealed-window phase runs on real data. This is what would
  have caught the two V56 reveal crashes (pandas W-offset, RegimeWindow subscripting).
- The dry run's outputs are organizer-side evidence, archived with the reveal docs; they are
  never participant-visible.

## Post-reveal

- `exposures.json` records every implementation-identity change, every book measured more or
  less than once, and the reason. Reveal docs state actual UTC periods, costs, and evidence class.
- Paper desks: prepare under the final reveal release, seam parity PASS before publishing any
  forward number, timer unit with desk-gate + single core + no bytecode; user selects desks.
