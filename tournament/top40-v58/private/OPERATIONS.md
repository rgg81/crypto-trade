# V58 organizer operations law

Derived from the V56 closeout (see `../top40-v56/private/V56-REFLECTION-V57-BRIEF.md`,
amended by organizer directive 2026-12-17). This file is organizer-side only; it never
ships in a kit and never reaches a participant lane.

## Standing law (non-negotiable)

1. Real Binance data; teams start blind; no data leakage ever.
2. Sealed windows (holdout, catchup) are opened once, by explicit user authorization, and are
   then burned. Never shorten, skip, retune, or re-open them.
   ORGANIZER DECISION 2026-12-17: this lineage reuses ONE fixed data division across editions
   (training 2021-10-04->2024-07-08, development 2024-07-15->2025-06-30, holdout
   2025-07-21->2026-07-20, catchup 2026-07-27->2026-11-24 on generation 3766c1c6...), declared by
   `calendar.reuse_disclosure` in the design. "Burned" then means: the same edition may never
   re-open its own seal, and no report may claim unseen confirmation over organizer-known tape
   (evidence class is code-capped at retrospective_screening when a disclosure is present).
   The inviolable core the user protects is PARTICIPANT BLINDNESS: sealed-phase bars and every
   prior edition's grades/lanes must never reach a V58 lane (kit audit, emission guards, mount
   isolation, registry snapshot). Each edition opens holdout then catchup once, in order, blind
   books only. Nothing window-derived or
   organizer-side reaches a participant: own-lane curves against published criteria only.
3. Classification ladder stays complete: IS -> holdout -> catchup -> paper. No direct-to-paper
   route exists in this codebase and none may be added.
4. Budget law: 3 rounds x 5400 active seconds per team; paper = no real orders, no capital.

## Freeze TODO before the field opens

- Run `tools/check_edition_v58.py --design tournament/top40-v58/design.json` to GREEN on the
  FINAL design (it conformed 2026-12-17 against the draft; re-run after any criteria change).

- The draft `design.json` carries `state=draft` and still lists the V56 (BURNED) holdout/catchup
  calendar. `design.sealed_window_freshness()` + `private/burned_windows.json` are now CODE gates:
  `prepare_release` and the reveal tool REFUSE burned overlaps (synthetic canaries exempt).
  At freeze time: choose FRESH windows (registry must return `[]`), append any other sessions'
  sealed ranges (v55/v57 owners) to the registry, run `tools/calibrate_v58.py`, set `state=frozen`
  with the TRUE `frozen_at`, rewrite rationales to criteria-only prose, record identities in
  `private/V58-FREEZE-RECEIPTS.md`.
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
- Resume/reuse across runs is IDENTITY-CHECKED by code (adversarial pass 1): cached `report.json`
  must match the current engine digest and requested phase; cached `v58-artifacts.json` must match
  the organizer tool digest + design digest; cached stage-2 selection must match the design digest
  and have `formation=blind_stage2`. Partial crash residue is renamed `report.partial-*`, never deleted.
- Kit/lane-feedback texts are outcome-free (no prior-edition results, no burned-window talk);
  `after_round` raises at emission if its composed feedback matches the leak regex, and
  `audit_v58_kit.py` now catches V52+ tokens (regex `\bV(?!58\b)\d{2}\b` + forbidden list).

## Adversarial review record (pass 1 + pass 2)

Pass 1 (deleg_d6024047) and pass 2 (deleg_e3ff8599) both returned BLOCK; every finding was fixed
and pinned by tests (suite now 110). Durable rules added:

- Burned/observed window gate (`design.sealed_window_freshness`) is CODE, enforced in
  `prepare_release` AND both reveal entries. Registry: `private/burned_windows.json`
  (`burned` = once-opened sealed windows, MUST carry `end`; `organizer_observed_not_sealed` =
  ranges the organizer watched live, e.g. paper desks — null `end` counts as "until now").
  Fresh windows must avoid BOTH lists. Append v55/v57 (and any sibling session) ranges BEFORE
  freezing; the registry digest pinned in the release binding proves which state authorized a seal.
- `load_release` recomputes the sealed identity and the embedded design digest: a hand-edited
  release.json is detected at every consumer, so no flag flip can bypass the freshness gate.
- Report/artifact reuse on resume compares the report's OWN sealed fields (binding.engine =
  bare engine digest, binding.design, organizer_tools, kit/training mount digests). Mismatch =
  STOP; a burned window is NEVER re-measured across an identity change — disclose and treat the
  book as measured. Reusing measurements is the rule; silently mixing engines is the crime.
- Sealed-phase evidence (P2 attribution, P4 capacity, P6 rally, block sign) is computed over the
  PHASE window being judged (holdout and catchup alike), never the evaluation-scope union.
- Participant-visible emission tripwires: `after_round._guard_no_leak` scans the COMPLETE
  feedback.json/feedback.md payload at the write site; `run_v58_hermes_tournament._guard_prompt`
  scans both prompt return paths (other editions, team ids, outcome fractions, window knowledge).
  Kit audit now also catches lowercase sdk identifiers, any `team-\d\d`, and field-size outcome
  fractions — with known false positives (5/8 folds criterion, v30 vol variable) excluded.
- Engine amendment (b6885a56) held: gate-input src stays engine-sealed; organizer TOOL digest
  covers reveal/report/feedback writers and is stamped on artifacts, never in the release binding.
- Composite stage-2 (`formation=composite_fallback`) is barred from sealed lanes at the
  consumption point, independent of design knobs. No-family legs under a configured mechanism
  registry count as `missing` (blocker), not a free pass.

## Pass-3 hardening (deleg_88e41c5e)

- Tripwires are OWN-ID aware: `after_round._guard_no_leak` and the runner's `_guard_prompt` allow
  a lane's OWN team id (structural repair failures legitimately name it) and block FOREIGN ids.
  Pass 3 proved the pass-2 version self-blocked every feedback write — any guard change must be
  exercised with a real roster-shaped payload, not just poisoned strings.
- The registry pin is now READ, not write-only: `prepare_release` snapshots the registry bytes
  into `<release>/registry-snapshot.json` (digest sealed inside the binding), `load_release`
  re-verifies the snapshot, and both reveal entries refuse to run when the LIVE registry has
  DELETED or REWRITTEN any snapshotted entry. Appends stay legal (that is how sibling sessions'
  windows get incorporated).
- Seal ledger: `private/seal-ledger.jsonl`, append-only, hash-chained, flock-serialized.
  `load_release` requires the identity inside an INTACT PREFIX (a fork after our seal does not
  lock the edition out; a break before it does; torn final lines self-repair on next append).
  HONEST SCOPE (pass-4 F3): the chain is ACCIDENT-DETECTING, not adversary-proof — anyone with
  write access can extend or regenerate it. The real witnesses are EXTERNAL: `git add` the ledger
  after every seal (it is tracked), and keep an off-box copy like the freeze receipts.
  RECOVERY (pass-5 F3): a torn final line self-repairs on the next append; a well-formed but
  divergent TAIL line (fork) is re-linked — identity kept, original quarantined to
  `seal-ledger.jsonl.rejected`, never silently dropped. Anything deeper: restore the ledger from
  git history (it is tracked) or the off-box copy, then re-run. Ledger and archive are 0600.
- Synthetic canaries (pass-4 F5): the exemption applies ONLY to fixture generations. If the
  design's data identity appears in the burned/observed registry, `sealed_window_authority`
  refuses even a `synthetic` design — no laundering real burned windows through a canary label.
- `synthetic` now lives INSIDE the sealed identity and must agree with the design's
  `evidence_class`; binding carries the true evidence_class for reports (law: stated, not collapsed).
- Freshness gate fail-closed upgrades: missing sealed phases raise, reversed registry entries
  raise, non-object entries raise named; `registry_contains(snapshot, live)` is the tamper helper.
- Kit audit also scans `.md`/`.json` for lowercase edition prose; `_kit_identity` is path- and
  symlink-sensitive.
- Ensemble stage-2 legs run the same mechanism registry as teams ("ensemble" IS a registered
  family); a missing panel blocks them like any book — no special dispensation.

## Post-reveal

- `exposures.json` records every implementation-identity change, every book measured more or
  less than once, and the reason. Reveal docs state actual UTC periods, costs, and evidence class.
- Paper desks: prepare under the final reveal release, seam parity PASS before publishing any
  forward number, timer unit with desk-gate + single core + no bytecode; user selects desks.
