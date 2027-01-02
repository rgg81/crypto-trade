# V73 organizer diary — "The Long Exam"

## 2026-12-31 — fork and design

- Forked `.claude/worktrees/quant-portfolio-blind-top40-v73` (branch
  `quant-portfolio-blind-top40-v73`) from the V71 head `374a7e1c` — infrastructure only.
  V72 belongs to another agent and was not touched or read beyond `git log`.
- Namespaces renamed v71→v73 (package, tools, tests); stage neutralized to `~/.desk-lab3`;
  V71's paper tool NOT carried over (the V71 desk lives in its own worktree); V71/V68 state,
  seals and results stay where they are — nothing was imported into `state/top40v73`.
- Roberto's directive: iterate again, same goal — models that work in ALL market conditions;
  generalization is the key; 2.5 years hidden at all cost (holdout + catchup, non-negotiable);
  no obligation to reuse other editions' ideas; modern finance engineering welcome.
- Design (PLAN.md): FORWARD chronology — graded visible futures 2021-01-04..2024-06-30
  (182 weeks = 7×26 blocks; the mania, May-2021, LUNA, FTX, the winter, the ETF run all
  VISIBLE this time), sealed holdout 2024-07-08..2026-07-06 (104w), sealed catchup
  2026-07-13..2026-12-28 (24w). Hidden total 2.48y. Spot intro 2018-04..2020-06 unchanged.
  Same shared sealed parents (futures aecb2a5a…, spot 914743c3…): zero new market bytes.
- New visible score (law P3-V73): certainty-adjusted seasonality = mean − std of the seven
  blocks' unique Sharpes, plus two structural gates: worst block > −1.0, and mean block ≥ 0
  at DOUBLE the graded costs (stress replay, futures only, 4× total). Rationale: V68's
  average (rho −0.17) and V71's era-min (rho −0.23) both failed to predict their seals;
  this edition scores structure and publishes rho honestly whatever its sign.
- Verdict keeps the house law (P1): joins-gates on the holdout, diversity cap 0.6, three
  frozen weight sets, luck line (10k block permutations, seed 73) + K=40 random bench,
  condition gates, catchup > 0, prequential split 2025-07-07.
- Calendar lint: selftest GREEN; design.json PASS (0 violations, forward geometry).
- design.py/verdict.py/feedback.py/run_v73_field.py/build_kit/lint updated for the new
  calendar and score; consistency asserted (gates in json == constants in code, blocks
  contiguous and exactly covering the graded window).

## Design pass 2 (2026-12-31, UTC)

- Graded window moved to 2021-01-18 .. 2024-07-01: the first candidate start (2021-01-04)
  carried only 39 of 40 coins in its first two weeks — the universe law is 40/40 every week,
  so the window starts a fortnight later. 180 weeks = five 36-week blocks (Mondays verified).
- Score law: mean minus std of the five blocks' unique Sharpes (fold_score), gates: worst
  block > -1.0, and mean block >= 0 at 4x costs (graded at 2x). V68's era-min kept as shadow
  for the edition's own A/B; verdict now reports rho(fold vs seal) AND rho(shadow vs seal).
- Mount keeps its whole front (floor=None): the shared generation starts 2019-09-30 exactly,
  and build_is_mount requires the floor strictly inside the range. A team may read 2019-2020
  futures history freely — the mount physically ends at 2024-07-01, so nothing after the cut
  exists to leak. visible_history stays as the calendar consistency wall only.
- Kit blindness: backtest.py example switched from --start 2025 --end 2026 (leaked seal years
  in an example!) to --start 2021 --end 2022. LEAKS tripwire refined: 2025+, 2024-08+,
  2024-07-08+ (2024-07-01 is the visible graded end and must stay writable in RULES.json).
- Adversarial notes kept as-is on purpose: mean-std punishes one brilliant block like one
  crash (symmetric by design; the asymmetric protection is the worst-block gate); 5 known
  block boundaries invite fold-tuning (mitigations: std penalty + stress floor + rho audit).
- Tests: rules+kit+field+tests 103 passed; store-gated tests run after FROZEN.json.
- V72 field still running (2h45m at check): no V73 trial or field starts while it lives.

## Stage + suite pass (2026-12-31, UTC)

- Law frozen (FROZEN.json): forward calendar, five blocks, fold score, gates, seals.
- Stage ~/.desk-lab3 built by v73_jail.prepare() from the v65 toolchain — never hand-made:
  python/, venv/ (rewritten symlinks + neutralized names), kit/, gate.py, data/ mounts.
- Mounts tripwired: spot ends 2020-06-28T23:00, futures ends 2024-06-30T23:00 — the seals are
  physically absent (bars, membership, notices, exits, funding all cut).
- kit/py still carried the V71 venv path (copied after the scaffold sed) — now .desk-lab3.
- Test dates must be Mondays: membership weeks are Monday-anchored; a Friday window makes
  the kit universe empty and the replay silently flat. Windows fixed to Mondays.
- SUITE: 61 passed, 0 failed (rules+kit+field+tests, incl. frozen-law and 40/40-weeks checks).
- Ready for: trial (2 teams) once V72's field releases the CPUs/gateway, then field 12x3.

## Trial attempt 1 + law addendum (2026-12-31, UTC)

- Drafts green: team-01 "The price no one wanted: reversion of forced-flow dislocations",
  team-02 "How many people it took to move a coin". Gateway PREFLIGHT PASS; no zombies.
- Round 1 grading crashed BOTH books at the stress replay: v9/coupled guards
  cost_multiplier in (1.0, 2.0) and V73's stress floor replays at 4.0 -> "unsupported
  execution scenario". m is a pure cost scalar (fees/funding/slippage); widened the set to
  include 4.0 and confirmed the two sealed shared generations still verify afterwards.
- Freeze discipline did its job: the runner refused to start with a changed law file;
  FROZEN.json got an append-only second entry naming the addendum. Trial relaunched on the
  kept lanes (ideas recorded, files survive; no team work lost).

## Field rounds 1-2 (2027-01-01/02, UTC)

- Drafts 12/12 distinct; round 1 closed 12/12 valid by 16:06Z.
- 17:12-17:28Z transient "Gateway starting: deadline" storm: team-03 and team-06 burned all
  three r2 session starts; team-09 recovered after one. Runner exited "2 teams stopped early".
  Resumed 2027-01-01T03:07Z (host had idled ~8h; nothing was lost — every valid result is
  cached, only the two interrupted lanes redo r2).
- r1 standouts: team-12 +0.38, team-04 +0.03; r2 so far: team-12 +0.62 (improving), team-05
  -0.84 (drawdown break on futures), team-04 +0.03, team-09 -0.11, team-02 -1.28, team-10 -0.64.
- close(1) overlap flags (max 0.5): team-03~team-05 (0.55), team-06~team-07 (0.62) — told to
  move away; final_book correlation cap will also act at the seal.

## Field closed (2027-01-02T07:23Z) — 36/36 valid, zero stops in round 3

r3 fold scores: 12 +0.62, 07 +0.57, 09 +0.52, 01 +0.39, 08 +0.27, 11 +0.11, 04 +0.03,
10 -0.22, 05 -0.12, 06 -1.11, 03 -1.71, 02 -2.09. Field mean -0.23, sd 0.87.
The A/B material is already visible: fold and era-min shadow DISAGREE on 07 (-0.37 shadow,
+0.57 fold), 08 (-0.92, +0.27), 09 (-0.79, +0.52), 02 (-1.28 shadow, -2.09 fold).
Which ordering predicts the sealed 2.48y better is the experiment.
Verdict preflight: plumbing OK, no sealed part opened. Next: P4 random bench (K=40), then
the one-shot seal run pending owner GO.

## P4 random-control bench (2027-01-02, K=40, doubled costs, full seal path)

Random books through the SAME sealed holdout+catchup replays (no team book opened):
- holdout unique SR: mean -0.38, sd 0.52, MAX +0.56 -> two-year blind alpha is strongly
  negative for noise; a team above ~+0.6 unique has beaten every random draw.
- catchup SR: mean +0.56, sd 1.06, p95 +2.45, max +3.26 -> the 2026 H2 catchup window is a
  luck machine; catchup height ALONE means nothing (V71's bench differed because windows differ).
- both-positive share 17.5% (7/40). The verdict's luck line must clear the max, not the mean.
