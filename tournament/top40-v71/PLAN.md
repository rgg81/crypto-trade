# Top-40 V71 — "Blow-Up Era" edition plan

Status: DRAFT PLAN. Forked from `quant-portfolio-blind-top40-v68` (9a10c996) on
2026-12-30. V70 runs on another agent and is not touched; V68's paper desk keeps running in its
own worktree. This branch is the organizer's improvement line carrying LESSONS-V69 v2 into
production.

## 1. Why this edition exists

V68 produced the program's first PROVEN verdict — PROVEN UNDER THE FROZEN RULE. The adversarial
review (LESSONS-V69.md v2) kept the process and cut the overclaim:

- the visible game had no measurable predictive power (rho = -0.17);
- the verdict's margin was rule-dependent (t 2.20 tilted; 1.63 under naive 1/vol);
- the honest forward anchor is prequential (~+0.43 Sharpe), not descriptive (1.38);
- the seal's real novelty at the program level is the CORRECTED UNIVERSE (delistings included).
  Pre-flaw generations were a survivor-only fiction — the 2021-23 blow-up era (LUNA, FTT, the
  whole cascade) has NEVER been honestly sealed, because no earlier edition's universe contained
  the coins that died.

V71's scientific step: seal the era the program always got wrong.

## 2. The calendar (INVERTED — the central design decision)

| part | dates | weeks | role |
|---|---|---|---|
| spot (visible) | 2018-04-16 .. 2020-06-29 | 116 | intro phase, idea discovery |
| futures (visible) | 2024-07-01 .. 2026-12-28 | 130 | graded rounds; five 26-week eras |
| visible_history | 2023-10-02 | — | teams' futures history floor (blurred seam) |
| holdout (SEALED) | 2021-01-18 .. 2023-01-16 | 104 | members + weights; one-shot |
| catchup (SEALED) | 2023-01-23 .. 2023-07-17 | 25 | tests the combined book; one-shot |

Why inverted: L13 (seals age — one rule-set per window). The 2024-07..2026-12 span has now been
sealed by V65, V67, V68, V69 and (running) V70 verdicts. The only rich span inside the corrected
tape that NO post-flaw verdict has rendered is 2021-01..2023-07. Teams tune on the recent two
years and are tested backward on the blow-up era — a harsher OOD transfer than forward, on data
nobody's tuning loop has ever scored.

The window contains: the 2021 mania, May 2021 crash, the 2021-11 top, the LUNA/UST cascade
(May 2022), the June 2022 flush, the FTT collapse (Nov 2022), the long winter, and the January
2023 relief rally. The delisting machinery, terminations table and forced-exit costs get their
first true out-of-sample exercise.

Blindness mechanics of the inversion (all enforced in code, not prose):

1. `calendar.visible_history` + `design.check` — history floor a label-horizon after catchup end.
2. `exam.replay` clamps the futures replay's training_start to the floor — the engine can never
   feed sealed bars into a graded replay.
3. The staged `/work/data` futures mount is built with `build_is_mount(..., floor=)` — bars,
   membership weeks, notices, exits and terminations before the floor DO NOT EXIST in the mount.
   The floor is blurred (2023-10-02, 11 weeks after the true seam) so the mount edge does not
   mark the catchup end.
4. Sealed replays use the full shared store (causal; same behavior class as V68: catchup replays
   refit through holdout bars, which the teams never see results of).
5. Sealed windows + engine identical to V68 (`aecb2a5a...` futures, `914743c3...` spot). No new
   data bytes.

Known cost of the inversion, stated up front: the program's rule iteration (V65..V70) KNOWS the
2024-26 window deeply and only weakly-knows 2021-23 through survivor-biased pre-flaw trials. That
asymmetry favors V71's seal, not hurts it: our design intuitions were burned on the wrong era.

## 3. The laws V71 ships (from LESSONS-V69 v2)

| law | mechanism | where |
|---|---|---|
| P1 rule-robustness | PROVEN only if EVERY frozen weight set (unique/vol, 1/vol, equal) clears the line of luck; line from 10,000 correlation-aware block-bootstrap tournaments; program trial register in design.meta | v71/verdict.py, tools/v71_verdict.py |
| P2 prequential honesty | weights fit on H1 (2021-01..2022-01), scored on H2; published in verdict.json; the paper desk's anchor | verdict.prequential |
| P3 visible score | era-minimum unique Sharpe over five 26-week weathers; V68 kind-minimum kept as SHADOW (result.json), A/B published post-verdict | feedback.measure, verdict.by_era |
| P4 placebo null | K=40 random control books through the identical sealed path, report-only | tools/v71_bench.py |
| P5 diversity cap | members pairwise-correlated ≤ 0.6 (greedy by unique) before weights | verdict.diverse |
| P6 capacity | deferred, on purpose: at desk sizes (≤ $100k) every book clears any honest ADV gate; the measure would be false precision. Ships when a real AUM question exists | — |
| P7 seal→paper KPI | verdict names the anchor; desk judged against prequential, not descriptive | PAPER flow (v71_paper.py fork) |
| P8 preflight | full decide-path rehearsal on VISIBLE dates before the seal opens | tools/v71_verdict.py --preflight |
| P9 lifecycle epoch | terminations.parquet sha+rows committed at seal; paper desk refuses on epoch change | verdict.lifecycle_epoch |
| L13 seal aging | windows advance: V71 seals 2021-23, never rendered on the corrected universe | design.calendar, lint V1..V7 |
| lint | inverted + forward geometry both validated; selftest fixtures | tools/v71_lint_design.py |

Unchanged law (not attackable, Roberto): teams blind; sealed historical windows; one-shot ledger;
verdict before paper; paper carries no real orders; no gate tuned to make a past failure pass.

## 4. Field

12 teams, 3 rounds, model `auto`, 90 min/round, same safety limits as V68 (they were never the
problem), same doubled-cost engine, same booksdk. CPU pair for grading/verdict: 17,18 (V68 cron).
Stage: `~/.desk-lab2` — V68's live paper machinery is untouched in its own worktree.

## 5. Procedure

1. Fork v68→v71 (done), data ids reused (done), design-draft + lint (done, PASS+selftest GREEN).
2. Kit: docs updated (done), RULES.json/averages regenerated after freeze; staged data with
   floor + blindness audit (both store edges and every lifecycle table re-checked against the
   floor).
3. Tests green, FROZEN.json (design + LAW files), commit+push.
4. Two-team trial (round 1, short clock), then the field.
5. After the field closes: `--preflight`, `v71_bench.py`, then the one-shot sealed verdict.
6. Verdict → (if proven) paper desk from 2026-12-28 with parity-or-refuse, anchored on P2 numbers.

## 6. What would make this edition a failure (pre-registered)

- the era-minimum score shows the same zero power as V68's score (rho vs sealed ≈ 0): accepted
  outcome; published as evidence that visible ranking is theater, feeding V72's design.
- no book passes the holdout (0/12): the blow-up era is harder than the tuned era; also a
  legitimate answer — the corrected universe's first honest seal may simply say "nothing
  generalizes into the cascade at n=12".
- the verdict is "positive, not proven" because one weight set misses the line: reported exactly
  that way; no reweighting ever after the seal opens.

## 7. Provenance

Source of rules: `tournament/top40-v68/LESSONS-V69.md` (v2, adversarially revised, commit
9a10c996). Spine: `tournament/top40-v16/NEXT-EDITION.md` §7-8. V68 evidence:
`tournament/top40-v68/private/{verdict,sealed-ledger}.json`, `PAPER.md`.
