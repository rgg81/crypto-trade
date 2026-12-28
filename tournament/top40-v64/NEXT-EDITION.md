# NEXT EDITION — V64 post-mortem and the plan that makes its mistakes impossible

Edition: top40-v64 (CLOSED 2026-12-28 by organizer directive).
This file is the V64 line's improvement plan, written inside the closed edition's own directory.
V64's `design.json` stays frozen as historical evidence — it is NOT a template.
Next free edition number for this line: **V67** (V65/V66 are parallel tracks owned by other
sessions; this plan borrows their proven geometry where it is right and says so).
Authority: Roberto's rulings of 2026-12-25 (3-round law, option-A el repair) and **2026-12-28
(next-edition law, recorded verbatim in CLOSEOUT.md §Next-edition law)**.

---

## 1. V64 in one paragraph

The field machinery was the best V-line ever ran: 12 blind `auto` teams, 3 rounds each, 36/36
graded in 17.7 h, zero engine failures, zero leakage incidents, corrected tape (a51f2dae), audited
kit e10ab659, release 63930aa2, 191/191 tests. The EDITION failed: its calendar put every
qualification window in a calendar future (holdout 2027-01-18..2029-01-15, catchup
2029-01-22..2029-05-14) while giving every team the entire existing tape (wall = 2026-12-21 =
coverage end), so no sealed verdict could ever be rendered inside the edition clock — it closed
with 1/12 IS-qualified and **zero promotion authority** — and 47 of its 72 pre-field hours went
into a law-certification loop (calibrations f1–f8, certificates f2–f5, sweeps 1–8, 432 puppet
rules) that rediscovered, the hard way, that its absolute walls had been calibrated on the dead
survivorship universe.

---

## 2. Failure ledger — root causes, with evidence

### F1. THE PRINCIPAL SIN: the holdout rule was broken (design geometry)

- **What happened.** Design frozen 2026-12-25T21:27Z with `training = development = 2021-10-04..
  2026-12-21` (the whole tape) and sealed phases strictly calendar-future (design.json `calendar`).
  Consequence chain: (1) teams were blind to *nothing*; (2) every generalization gate existed only
  in 2027–2029, i.e. 13–25 months after field close; (3) the edition could not conclude; (4) when
  Roberto shut it, there was no sealed evidence to even grade against.
- **Root cause (the reasoning error, not the typo).** Same-day reaction to the survivorship-flaw
  discovery (b2d372ac, 2026-12-25 14:23): the whole visible tape + all prior sealed windows were
  *organizer-burned* (V62 reveal-all, V63 holdout opened 2026-12-24/25, prior numbers measured on
  the defective generation). The amendment demanded gates "unseen by teams **AND organizer** at
  freeze" — a purity condition that only future dates can satisfy. That made every gate
  unrenderable inside the clock.
- **Why it was the wrong premise.** Teams in each edition are NEW and blind (roster law: all
  `auto`, fresh OS-jailed lanes, blindness test on participant surface). Organizer knowledge of a
  window contaminates *organizer decisions*, which is already policed by: criteria freeze before
  feedback, the exposures register (mandatory disclosure — v64 `private/exposures.json`), and the
  IS→sealed→catchup→paper classification law. Team-blindness is the operative blindness. Demanding
  organizer-blindness bought a false guarantee at the price of the entire tournament.
- **Roberto's law (2026-12-28), now tournament law:**
  1. generalization is tested on a **SEALED 2-YEAR HOLDOUT INSIDE the existing corrected tape** —
     teams blind to it; the training/IS wall sits ≥ 2 years + buffer before the tape end; no lane
     mount ever contains sealed bars;
  2. the **verdict renders within weeks of field close** — calendar-future qualification gates are
     rejected law;
  3. after the verdict: **6 months of paper (the catchup) for winners**, then close;
     *(amended same day, 2026-12-28: the catchup is a HISTORICAL sealed window — Jul..Dec 2026,
     inside the tape — so the verdict covers it too; the live paper desk follows the verdict.)*
  4. every edition improves from the previous; teams always new and blind.

### F2. The validator enforced the mistake instead of catching it

- `src/crypto_trade/tournament/v64/design.py` (L854–866): when
  `data.evidence_class == "forward"` the design law REQUIRES `coverage.end ≤ min(holdout.start,
  catchup.start)` — "covered sealed bars are retrospective by construction". The rule that was
  supposed to guard evidence honesty *actively rejected* Roberto's geometry (a sealed window that
  already exists) and *blessed* the unrenderable one. check-edition GREEN therefore certified a
  design with no possible verdict.
- **Lesson:** evidence-class rules must be checked against the RENDERABILITY law (can this edition,
  with data it declares, actually conclude?) before they are checked against purity. A tournament
  with a 2-year verdict horizon is a research program, not a tournament.

### F3. Three days spent certifying law (2026-12-25 14:32 → 2026-12-27 13:20 ≈ 47 h)

Sub-causes, each independently expensive (DIARY anchors, all under ## V64):

- **(a) Inherited constants from a dead universe.** The walls (win ≥7/10 folds, ≥12/20 blocks,
  underwater ≤13,140 h, rally capture, endpoint rally clause) were tuned on generation 3766c1c6,
  where the EW basket printed +140% where truth was +20% (80 survivor-only coins). On the corrected
  tape (endpoint ≈ −87%) these were *market verdicts mislabeled as model verdicts* (DIARY R5-B).
  None of this was known at fork time, so it was rediscovered through the certifier: f2 0/4,
  f3 0/6, sweeps 1–3 0/6 / 0/24 / 0/8, puppet searches 144+180+108 rules → zero clean.
- **(b) The witness bar conflated two different questions.** I1 certification needs ≥2 clean kit-
  shape witnesses. When none could pass, the failure was ambiguous between "law is too strong
  (geometry)" and "witness configs are badly sized (knobs)". The loop kept assuming knobs. Three
  real law changes came out of it (R4 path-relative rally 87cf53ba; R5-B sleeve-relative verdicts
  c242e04e; R6 episode-scoped el 0f0eb1a4) plus one rejected amendment reverted byte-identically
  (43d529b1). The geometry-vs-sizing question should have been put to Roberto after f3 (0/6),
  ~40 h earlier; it was finally escalated only at sweep-8, correctly and with proof (DIARY
  "sweep-8 final geometry … the window is EMPTY for the tilt family").
- **(c) A silent data-correction collision: el ceiling == governor halt.** The
  `execution_liquidity` spec ceiling 0.15 equals the engine halt governor 0.15. On the old smoother
  tape chronic 3x-cost drag never reached the halt, so the collision was invisible; on the corrected
  tape every engaged leg with vt ≥ 0.17 halted at 15.0x% and failed el by construction, while
  fold-2 needed vt ≥ 0.18 — an provably empty window for the whole tilt/carry/nrv class. Nobody
  ran a spec-vs-engine-constants audit when the tape was swapped. (V63 certificate on the old tape:
  feasible=True — same law, opposite conclusion. This is what "silent data-correction consequence"
  means.)
- **(d) The rebind tax.** Every law word change costs a full chain: recalibration → design rebind →
  toolchain re-provision → kit re-export → re-certify. V64 paid it f2→f8 (f7 retired unbound:
  calibration minted from the pre-review cut — the mandatory re-attack changed qualification.py
  after the build had already started; DIARY "ordering law, self-caught"). No single command made
  the chain cheap, and no rule enforced *review-before-expensive-run*.
- **(e) Stale-identity landmines after the fork:** v53-era wall literals in the field driver
  (823f1e10), stale `stage2_ensemble` pin in check-edition (f2c623f6), CPU18 runtime literal caught
  live (DIARY: design freeze note), forked docs. Each one is minutes-to-hours and they all hit in
  the same pre-flight window.

### F4. Residual law debts knowingly left open (disclosed, must close in V67)

- The cert pass bar (`numerical_status` + folds + account + generalization under
  `process_only_visible_slice`) does NOT bind the IS scorecard: both f5 witnesses missed the full
  gate card (rally capture 1/6 < 4, sign 5–6/20 < 0.60) and certified anyway (DIARY cert-f5 caveat).
  Regime-capture weakness is untested by the bar that admits the edition to run.
- The ≥2-witness bar has **no family-diversity rule** — both passing witnesses were tilt twins of
  one SDK file.
- F3 artifact re-derivation does not cover stress rows (el exempt from self-attestation re-check).
- team-12 r1 burned 3 attempts on `missing /work/lane/strategy.py` (field-log L67–69): the kit
  workflow doc lets an `auto` team end a round without the file at all; costs a whole round.

### F5. Clock arithmetic (for planning, not blame)

7 days opening→field (data flaw + 4 law repairs + 5 certificates + 8 sweeps) + 17.7 h field +
IS complete 2026-12-28T09:17Z → closed with no seal possible. The field needed zero rework.
**The pre-flight was the edition's entire cost of the inherited defect.** V67 starts from a healthy
tape, so all of §4's budget goes to making the pre-flight ≤ 36 h and the verdict ≤ 14 days.

---

## 3. What V64 proved that STAYS law (carried forward unchanged)

1. **Field rig is sound end-to-end on corrected data**: OS-jailed blind lanes, audited kit,
   release-bound stage, seal ledger, single-shot window access, `auto` roster, 3 rounds
   (`ROSTER LAW`/`ROUND LAW` ≤3 — breadth of ideas, not refit depth), 36/36 grading, concurrency 4
   on the assigned cores, Hermes transport with per-team isolated homes. Keep the exact launcher.
2. **R4** path-relative rally participation (runup/best-mark bars; V65 confirms: rally windows on
   the corrected tape carry 31–54% intra-window drawdown before recovery — endpoint anchors punish
   honest books).
3. **R5-B** sleeve-relative fold/block/underwater verdicts (judge the model, not market direction;
   thresholds unchanged, only the reference point moves; fail-closed on missing basket evidence).
4. **R6** episode-scoped execution_liquidity damage, ceilings frozen at 0.15, keyed on family,
   hour-precise inline dd measurer (day-granular calendar reporter cannot take hour-aligned
   windows — the crash-prone first cut is the reason for the ordering law).
5. Crisis-fold outcome tiering under the frozen crash rule (sealed tiering = identical rule,
   `_tier_sealed_verdict`), fold geometry tiled from each executed sealed phase (the V63 t-02
   mislabel cannot recur).
6. Exposures register v1 + prior_exposure in the design (mandatory disclosure of organizer burns —
   this is the mechanism that makes teams-blind-but-organizer-aware honest).
7. `test_participant_surface` blindness guard (it caught a prior-edition-prose leak mid-commit —
   DIARY R5-B; keep and extend it, see W5).
8. The five sealed-verdict checks rebound to sealed dates only:
   positive_fold_fraction, bear_fold_resilience, all_fold_risk_activity_costs,
   crisis_fold_resilience, full_account_safety (the flaw that voided V62 t-05 / V63 t-02 seals is
   fixed in v64 source; carry the fix into the fork).
9. Paper-desk non-cheating law (frozen bundles, marks to evidence ledger only, never reach teams,
   no tuning while tape visible).

---

## 4. V67 DESIGN LAW — the next edition, concretely

### 4.1 Data
- Source: corrected generation **a51f2dae** (805 coins incl. LUNA/FTT/USTC collapses), read by
  reference from `~/crypto-trade-data`, zero edition-owned market bytes. Append-only extension to
  the freeze date via `tools/extend_generation.py`; never edit/delete 3766c1c6 (defective, voided)
  or the shared index — live diagnostic desks still read it.
- Universe: full USD-M perpetuals with delistings honored (collapse coins included while listed).

### 4.2 Calendar (Roberto 2026-12-28 law — fully INSIDE the existing tape, no calendar wait)
Let **T0 = tape end at design freeze** (a51f2dae grid reaches 2026-12-21; extend additively to the
freeze Monday, then seal — the windows below shift with T0, the structure does not).

| window | geometry | value at T0 = 2026-12-21 | who sees it |
|---|---|---|---|
| training / visible (IS) | 2021-10-04 .. W | .. **2024-06-24** (142 w) | teams (all they get) |
| maturity gap | 7 d, nobody trades | 2024-06-25..2024-06-30 | — |
| **sealed holdout** | **104 weeks = 2 years** | **2024-07-01 .. 2026-06-29** | **no lane; one-shot reveal** |
| maturity gap | 7 d | 2026-06-29..2026-07-05 | — |
| **sealed catchup** | **24 weeks = Jul..Dec 2026 (Roberto 2026-12-28)** | **2026-07-06 .. 2026-12-21** | **no lane; same one-shot** |
| verdict | rendered from the two sealed replays | **within days, ≤ 14 d hard budget after field close** | — |
| paper | winners' LIVE desk after the verdict, weekly marks to evidence ledger | starts ≈ verdict day | organizer desk |

- The ladder is now **entirely existing data**: the 2-year holdout tests generalization, the
  6-month catchup (July–December 2026) confirms on the freshest span — regime-tiled, doubled-cost,
  full binding card on both. Nothing about the verdict waits on the calendar; the forward-paper
  phase is promotion after the verdict, not a qualification gate.
- Organizer burns over these spans (V65's revealed holdout 2024-12-23..2026-12-21, V66 hidden-coin
  era) are disclosed via prior_exposure + exposures register and carry NO promotion authority;
  team-blindness is the operative blindness (F1 lesson). Reveal stays single-shot to keep the seal
  maximally clean.
- ~142 weeks of training slice is still the longest honest development span any edition has had
  (V65 ran 203w visible with the same shape and it discriminated: 2/12 teams advance vs 2/40
  random, visible↔holdout correlation 0.65 vs 0.01).
- Development phase may equal training (visible-slice wall law) but is NEVER A PROMOTION GATE: the
  ladder is IS → sealed holdout → sealed catchup → paper; classification law unchanged.
- `maturity_gap_days ≥ label_horizon_days` law kept (7/7 baseline).

### 4.3 Sealing machinery (what "blind" means in bits)
- `stage/training/is-<hash>` built from data **strictly < W**. Preflight asserts, fail-closed:
  (1) every lane mount, kit file, jail spec, and grader-visible store contains **zero bars ≥
  holdout.start**; (2) the sealed generation is readable only by the reveal CLI path; (3) seal
  ledger records each one-shot open (V64 already has all three — promote them from convention to
  hard preflight asserts with tests).
- Organizer burns of the sealed span (certificates, sweeps) are PERMITTED iff no sealed outcome or
  window-derived signal reaches a team before reveal, and disclosure via exposures register is
  mandatory (Roberto 2026-12-28, verbatim intent #2). To keep the seal maximally clean anyway:
  V67 certificates size witnesses on the VISIBLE slice only, and the reveal is single-shot.

### 4.4 Validator law changes (fork v64/design.py → v67/design.py)
Delete and replace the F2 rule:
- **REJECT** `evidence_class == "forward"` as a qualification design (keep the class only for
  organizer-only research tracks, never a ladder).
- **ADD renderability law (hard errors, all at freeze, checked before anything is provisioned):**
  1. `holdout ⊆ data.coverage`, `duration(holdout) ≥ 104 weeks`, and `catchup ⊆ data.coverage`
     with `duration(catchup) ≥ 24 weeks` (Roberto 2026-12-28: the catchup is a historical sealed
     window — Jul..Dec 2026 — not a calendar wait);
  2. `coverage.end − catchup.end ≤ maturity margin` (the seal block must END where the tape ends
     or the tail after it is declared and disclosed);
  3. `training.end ≤ holdout.start − maturity_gap_days` and
     `holdout.end ≤ catchup.start − maturity_gap_days` — teams blind by construction, phases
     chronological;
  4. every declared ladder phase must be renderable within `verdict_deadline_days` of field close
     (the live PAPER desk is excluded: it is post-verdict promotion, not a qualification gate);
  5. cross-check against lane mount geometry (§4.3 assert) as part of check-edition, not as a
     separate manual step.
- **ADD edition design-lint tool** (`tools/simple/lint_edition_design.py`) runnable against ANY
  edition's design.json without importing its namespace: flags calendar-future holdouts, seals
  shorter than 104w, walls past coverage − 104w. One command; CI-admissible; this is the tripwire
  that would have stopped V64 on 2026-12-25T14:23.
- Law tests pin each of the five rules with a discriminating pair (accept Roberto geometry / reject
  V64 geometry verbatim as the negative fixture — V64's own design.json is the regression corpus).

### 4.5 Certification budget (turning 47 h into ≤ 12 h)
- **Timebox:** law certification has a 12 h wall from fork; the field launches at T+36 h pre-flight
  max. Breaching either triggers a stop-and-report to Roberto, not another sweep.
- **Two-failure rule:** if the certificate goes 0-feasible twice on the same wall *identity* (same
  clause family binding), STOP knob sweeps; classify the failure (sizing vs geometry vs spec
  collision) and escalate with numbers. V64's sweep-8 escalation was excellent engineering and
  arrived ~40 h late.
- **Migration audit (NEW, cheap, run once per generation swap before any calibration):**
  (1) spec-vs-engine-constants collision sweep — every stress ceiling vs governor halt vs
  account-reset composition (the el-15% collision class);
  (2) absolute-wall feasibility probe — the archived leg corpus replayed on the new tape, one pass,
  report which walls are now market-direction demands (the R5-B class);
  (3) basket-statistics diff (EW endpoint, drawdown floors) printed into the DIARY at fork.
  V64 discovered all three through 8 calibrations; the audit above is ~2 h on cached legs.
- **Witness bar fix:** ≥2 clean witnesses spanning **≥2 distinct families** (closes the tilt-twins
  debt); the certifying replay must run the FULL gate card as *binding* or explicitly carry
  `advisory:<clause>` disclosures approved by Roberto at freeze (no silent process_only gaps).
- **Degenerate probes stay mandatory** (they caught nothing wrong in V64 — they are cheap; the
  bar they guard is real).

### 4.6 Tooling fixes (the rebind tax and the landmines)
- One command `python -m tournament.v67.preflight certify-rebind` doing
  calibration → design rebind → toolchain re-provision → kit re-export → check-edition →
  (re-)certify, idempotent, hash-disciplined, refusing to run when src is dirty
  (f7's ordering lesson: **the mandatory re-attack is a gate BEFORE expensive runs, never a tax
  after them** — encode as: certify-rebind refuses if the change under review lacks a recorded
  adversarial-review line in the DIARY).
- `check-edition` derives every literal (wall dates, CPU ids, ensemble presence, round budget) from
  the frozen design; a fork-identity grep (`tools/simple/edition_identity_sweep.py`) rejects any
  other-edition namespace/version literal inside the new namespace + participant docs. V63/V64 paid
  for this class of bug at least four times (CPU15/17/18, stage2 pin, v53 wall literals).
- Runner admission: a submission missing `/work/lane/strategy.py` fails fast INSIDE the attempt
  with the file restored from the last checkpoint, and does not consume one of the 3 attempts
  (fixes team-12 r1 triple-burn; F4).

### 4.7 Teams and clock
- 12 fresh `auto` teams, 4 families × 3 (trend, neutral_rel_value, carry, regime_gated_MR,
  convex_vol_breakout rotation as in V64/V65), 3 rounds × 5,400 s, concurrency 4, assigned cores,
  Hermes transport (preflight token-plan `auto` stream check as in field-log L1).
- Budget arithmetic proven by V64: research ≈ 70–90 min + measure ≈ 0.9–2.1 h per leg → full field
  ≈ 18 h. Verdict: holdout+catchup replays for ≤12 books × both cost tiers fit comfortably in the
  ≤14-day window (V65 rendered in ~1 day after field close).
- Deep-dive suite (deflation, rank-IC, ablation, sleeve family on control lanes — the V63
  ab00ecfa fix) stays in the ladder as IS-class diagnostics, uniform per book.

### 4.8 Post-verdict paper (separate from the catchup — do not conflate them)
- The **catchup is a sealed REPLAY window inside the tape (Jul..Dec 2026), part of the verdict** —
  it is not the paper desk. A book clears the ladder only after passing both sealed replays.
- Winners (those passing the sealed holdout **and** sealed catchup on the full binding card +
  inference) then get a **live paper desk** (frozen bundle, evidence-ledger marks, weekly cadence,
  CPU-isolated — V65 desk pattern with V64's non-cheating law). This is promotion, post-verdict.
- Losers: honest closeout. Classification labels forever: IS / sealed-holdout / sealed-catchup /
  paper. Nothing jumps to paper without both sealed passes; nothing here is ever real-order
  authority.

### 4.9 Known external risks (state them, don't relearn them)
- 9/10 of all corrected-tape books may still fail the seal (V63: 0/10; V65: 2/12 advance; V66-era
  verdict "positive, not proven"). A field where 0–2 books pass is a VALID outcome, not a disaster —
  the disaster is an edition that can never render that verdict. Budget for it: the reveal tool
  must produce the full holdout table even at 0-qualified (`holdout_field_v67.py --all-teams` —
  the V64 reveal rule: needs --all-teams when 0 IS-qualified).
- The tilt/carry/nrv fold-2-vs-el window: R6 (episode scoping) opened it, but V67 must re-run the
  migration audit on its own tape slice — do not assume; the window is a property of the tape, and
  the tape grows.

---

## 5. Work breakdown (order and budget; total pre-flight ≤ 36 h wall)

| # | step | budget | gate to next |
|---|---|---|---|
| W0 | fork namespace v64→v67 (identity sweep green; no design.json carried — rebuilt from §4) | 1 h | grep-lint clean |
| W1 | validator law rewrite (§4.4) + 5 law tests + lint tool + negative fixture = V64 design.json | 3 h | suite green |
| W2 | tape append to freeze date; basket-stat diff; sealing asserts (§4.3) in stage builder | 2 h | preflight GREEN |
| W3 | migration audit (§4.5) on archived leg corpus + collision report into DIARY | 2 h | no spec collision |
| W4 | calibration (single f1) + I1 certificate with 2-family witnesses, full gate card binding | 4 h | feasible=2 else two-failure rule → escalate |
| W5 | kit + participant docs (rules frozen; blindness test incl. new leak classes: no mention of V64/65/66 outcomes, windows, or the survivorship story) | 2 h | test_participant_surface green |
| W6 | check-edition GREEN → release → seal ledger → field launch | 2 h | launcher = V64's, unchanged |
| W7 | field (12×3, ~18 h wall) | — | 36/36 graded |
| W8 | sealed reveal ≤ 14 d after close (single-shot, one-shot authorized windows, ledger) | 6 h compute | verdict file |
| W9 | winners' live paper desks (weekly marks, non-cheating law) → close edition | 2 h setup | desk live |

## 6. Acceptance proof that V64's mistakes cannot recur

1. Loading V64's real frozen design.json through the v67 validator + lint tool raises BOTH errors:
   forward-class rejection AND sealed-windows-outside-coverage (one negative fixture per F-rule).
2. Inside-tape but short windows are rejected: 52-week holdout (L3), 7-week catchup (6-month law),
   catchup overlapping the holdout tail without its maturity gap (L4), training wall at/after
   holdout start (L4), replay-window catchup in a calendar future (L2), undeclared burned tail
   past the sealed block (L5).
3. Stage builder refuses to mint `is-*` training when any mounted bar ≥ holdout.start (seal assert).
4. `certify-rebind` refuses dirty src / missing adversarial-review line (ordering law).
5. Runner admission gives the attempt back on a missing strategy.py (behavioral test).
6. check-edition fails on any forked literal foreign to the frozen design (identity sweep test).

## 7. Standing rules restated (so this file is self-sufficient)

- Data by reference, additive only, sealed by id; freeze criteria before feedback; never tune gates
  to pass previous failures; every report states UTC period, exclusive end, costs, evidence class;
  one numerical thread on the assigned CPU; participants start blind, exports leak-audited; paper
  authority = zero real orders; ≤3 rounds; verdict in days (all windows are historical). Ladder:
  **IS → 2y sealed holdout → 6mo sealed catchup (Jul..Dec inside the tape) → live paper for winners.**
