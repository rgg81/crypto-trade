# Top 40 V68: "Deep Weather"

Status: DRAFT PLAN for approval. Forked from quant-portfolio-blind-top40-v67 (736c40b8) on
2026-12-28; V67 was running its field and was NOT modified by this branch.

Goal: the V67 all-weather machine, tested on MORE market history: teams learn on 2017–2024
(spot from autumn 2017 — the mania, the 2018 winter, the 2019 grind, the 312 crash, the 2020
revival — plus futures 2020–2024), and are judged on two hidden periods inside the tape exactly
as Roberto ruled (2026-12-28): **2 years holdout, 6 months catchup, both historical**.

Why this exists: V64 died (CLOSEOUT: "worst ever") because its gates were calendar-future and its
law-certification burned 47 h; the full post-mortem and its encoded laws live in the V64 worktree
at `tournament/top40-v64/NEXT-EDITION.md`. V67 proved the right shape in one day. V68 = V67's
shape + V64's discipline + the deeper tape.

---

## 1. Inherited from V67, unchanged (frozen law — do not re-argue)

- 12 `auto` teams, 3 rounds × 90 min, ≤5 parameters, no internet, OS-jailed lanes, neutral names,
  one short two-team trial before the field.
- Idea draft first: teams choose one after another, see earlier ideas, must pick a different one.
- Round-1 direct signal test before any book; one idea replacement allowed in round 1 only.
- Overlap ≤ 0.5 after rounds 1 and 2 (measured on market-neutral returns — the V67 §10 fix: stops
  make unrelated books correlate 0.6, overlap is computed after removing that shared part).
- Score = worst of crash/rally/flat quarter Sharpes, spot + futures together, market-neutral.
  Guides the teams, decides nothing.
- Holdout picks (every limit, Sharpe > 0, market-neutral Sharpe > 0 and > always-short book);
  all that pass join with risk-weighted shares; catchup tests the final book ONCE.
- Verdict tiers Proven / Positive / Failed, pass-rates precomputed with the real code
  (`v68_pass_rates.py`, fork of `tools/v67_pass_rates.py`), luck line from the teams' OWN books
  (1,000 reshuffled-month tournaments), 20 random books for information.
- Cost 2×, delisted coins honored (delisting_extra_bps 25), weekly-40 universe, one free week
  between team data and the seal, no rule changes after freeze, nothing pushed before the verdict.

## 2. NEW in V68 — the deeper tape (Roberto: "use the old data to test and train more scenarios")

| part | period | notes |
|---|---|---|
| spot prices | **from 2017-09-01** (`~/crypto-trade-data/spot-2017-2020`) | 2017 mania + China-ban shock included |
| spot graded | first full week with 40 coins having 90 d of history (V67: 2018-05-07) .. 2020-06-29 | recompute at data step, do not copy the date blindly |
| futures graded | 2021-01-18 .. 2024-06-24 (first week with 40 coins; 2020 half-year is history only) | as V67 |
| **holdout (SEALED)** | futures **2024-07-01 .. 2026-06-29** (104 w = 2 years) | Roberto law |
| **gap (NEW law)** | **one free week 2026-06-29 .. 2026-07-05** | no weekly return touches both seals (V67 ran them back-to-back) |
| **catchup (SEALED)** | futures **2026-07-06 .. 2026-12-28** (25 w ≈ Jul..Dec) | Roberto law, historical |
| verdict | days after field close (single reveal compute ~2 h) | |
| paper | winners' live desk AFTER the verdict, weekly, Monday 01:00–03:15 UTC | promotion, not a gate |

- **Era test (new, round 1):** the signal test must show the idea's edge in 4 of 5 market eras
  — 2017-18 (mania→crash), 2018-19 (grind down), 2020 (flash crash + revival), 2021-22 (top +
  LUNA/FTT collapses), 2023-24 (chop + rally) — and no single year may carry > 60% of the edge.
  This is what the old data BUYS: an idea that only works in the 2021-22 futures style dies here,
  honestly disclosed to the team at measurement.
- Worst-regime score gains the 2018 winter and 2020-0312 quarters: 12+ crash quarters visible vs
  10 in V67 — harder idea selection, same rules.
- Spot stays evidence-only for shorts (no funding, hard to short 2018): the plan states it, the
  kit states it, the scorecard reports spot/futures columns apart (V67's feedback fix).

## 3. Sealing machinery (V64's discipline onto V67's shape)

1. **Tripwire before freeze**: `tools/v68_lint_design.py` — hard errors: holdout < 104w (V1),
   catchup < 24w (V2), graded wall not ≥ 7d before holdout start (V3), holdout end not ≥ 7d
   before catchup start (V4 — **V67's own design.json is the negative fixture for this one**),
   any sealed window beyond the tape end or any future-class gate (V5/V6, the V64 death rule:
   `tournament/top40-v64/design.json` is the standing negative fixture).
2. **Seal ledger + one-shot reveal CLI** (from V64 `private/seal-ledger.jsonl` practice): every
   read of a sealed generation is a committed, ledgered, single-shot event; the reveal tool prints
   the full table even at 0-qualified (`--all-teams` rule).
3. **Exposures register**: V67's revealed spans (2024-07..2026-12, opened after its verdict) and
   V64/V65/V66-era organizer burns are disclosed as organizer-known history. V68 teams are new and
   blind — team-blindness is the operative blindness (V64 F1 lesson, now permanent law).
4. **Blindness, twice**: V67's fresh-AI audit of everything a lane can see, PLUS V64's mechanical
   guards: `test_participant_surface` (no prior-edition prose/dates/names in kit or docs) and the
   identity sweep (no foreign-edition namespace literals in tools/runner — V64 paid for stale
   v53-era wall literals at 23:04 on its launch day).
5. **Stage cut**: `is-*` training built strictly from bars < graded wall; preflight fail-closed
   assert that no mount, kit file or jail spec contains a sealed bar.

## 4. Field-process improvements (small, from evidence)

- Attempt give-back: a round ending `missing /work/lane/strategy.py` (V64 team-12 burned 3
  attempts this way) restores the last checkpoint, gives the attempt back, and logs it.
- Launch memory precheck: field refuses to start below 16 GB free (V67 risk: a neighbor took 24 GB
  on 2026-12-27 and stopped desks); keep 2 GB/team, 7 GB field, grade-wait gate.
- Resume law kept (V66: a session that dies mid-round keeps its remaining time).
- Every expensive stage transition (calibration-like builds, reveal, desk launch) requires its
  change's adversarial re-attack recorded in the diary BEFORE the run starts (V64's f7 lesson:
  review is a gate, not a tax).
- Two-failure escalation: any gate that returns zero-feasible twice on the same wall identity stops
  knob-tuning and becomes an organizer decision with numbers (V64 spent 40 h learning this).

## 5. Verdict card and reporting

- Binding gates: V67's set (limits, Sharpe > 0, market-neutral > 0, > always-short, crash/rally/flat
  loss caps, catchup pass). Nothing inherited from V64's wall stack — V64's own post-mortem is the
  evidence that more gates do not make a better verdict.
- Reported beside the binary (V64's continuous-margin law): per-era Sharpe, deflation, rank-IC,
  ablation vs the signal-free execution-matched twin of the same sleeve (carried V63 fix), random-
  book distribution, luck percentile.
- 0/N passing is a VALID verdict (V63: 0/10; V65: 2/12; V66: positive-not-proven). The edition's
  job is to RENDER it in days, not to guarantee a winner.
- After the verdict: winners → 6-month live paper desk; everyone sees the full all-period table;
  close.

## 6. Steps and budget (V67's one-day clock + V64's tripwires)

| # | step | done when | time |
|---|---|---|---|
| 1 | Roberto approves this plan | yes | |
| 2 | Data: spot-2017 build rule recompute (first 40-coin week), futures gen a51f2dae + additive extension to 2026-12-28 (shared with V67's forward grids — by reference, never re-copy), sealed parts frozen | counts printed, lint PASS on draft design | 1–2 h |
| 3 | Rules in code (v68 namespace fork, era test, gap law, lint + negative fixtures incl. V64's and V67's design.json) | tests green incl. 6 lint negatives | 2 h |
| 4 | Kit + docs (neutral names), mechanical + AI blindness audits, seal ledger + exposures register live, two-team trial | both audits clean | 2 h |
| 5 | Field 12 × 3, concurrency 4 | 36/36, books committed BEFORE any seal read | ~15 h |
| 6 | Holdout → final book committed → catchup → verdict file | verdict written | ~2 h |
| 7 | Report: full tables, evidence classes, UTC periods, costs | Roberto has it | 1 h |
| 8 | Paper desk setup for winners (if Roberto wants) | desk live on Mondays | 2 h |

Pre-flight wall budget: ≤ 24 h (V64 spent 47 h on certification alone — the whole point of §3–4).

## 7. Risks

- Sealed spans overlap V67's: organizer-burned, disclosed (§3.3). Teams are new; the AI-model
  memory risk is handled as V67 does (coin names/dates forbidden in code; the catchup is the
  freshest and least-rememberable span — V68 deepens the visible side, which does not worsen this).
- One rally quarter in the holdout (the average coin fell ~73% 2024-07..2026-06): unchanged from
  V67, disclosed.
- 2017-2020 spot is a different market (no perps, thin books): it TRAINS scenarios and tests ideas;
  promotion economics stay on futures. Stated in the kit, not discovered by teams.
- Memory/disk pressure on this host (V67 risk list inherited; disk: reuse by reference, ~15 GB).

## 8. Considered and left out

- V64's 8-host-stress suite: calibrated on the dead survivor tape, and its el ceiling collided
  with the engine halt (V64 F3c). V68 keeps V67's simpler armor (2× costs, delisting bps, crash-
  quarter caps). Revisit only if the paper desks show a gap the scorecard missed.
- Hidden coins (V66: weak test, 0.97 correlation), >3 rounds, >12 teams (Roberto: new ideas and
  new editions beat more tuning), non-crypto data (engine change), folding V67 into V68 (it is
  running; its verdict stands on its own).

## 9. Sources of every law in this file

- V67: `tournament/top40-v67/PLAN.md` + design.json (approved, running).
- V64: `tournament/top40-v64/CLOSEOUT.md` + `NEXT-EDITION.md` + DIARY (failure ledger F1–F5).
- Roberto 2026-12-28: proper holdout not hidden coins; 2 years holdout; 6 months catchup;
  catchup historical Jul..Dec 2026; verdict in days; old data from 2017 to broaden scenarios.

## 10. Status

- Step 1 PLAN: approved by Roberto 2026-12-28 ("go ahead").
- Step 2 DATA: done 2026-12-28. `tools/v68_check_data.py` (read-only) verified both V67-line
  generations by the engine's own accessors and recomputed the graded starts from the rule.
  **The spot rule gives 2018-04-16 (40/40 coins, held through 2020-06-28), three weeks earlier
  than V67's copied 2018-05-07 — V68 uses the recomputed date; V67's own copy was blind.**
  Futures: graded 179w 2021-01-18..2024-06-24 (40/40), holdout 104w, catchup 25w all 40/40,
  coverage to 2026-12-28. `data-spot.json` = 914743c3…, `data-futures.json` = aecb2a5a…
  (reuse by reference, zero new bytes).
- Step 3 RULES-IN-CODE: done 2026-12-28. Namespace `v68` forked from v67; `design.check` now
  refuses a catchup that starts inside one label horizon of the holdout (law V4, with the V67
  back-to-back calendar as a refused test case); `design.ERAS` names the five eras; the round-1
  prompt and kit `RULES.md` carry the era test (≥4/5 eras, >60% in one year = year's idea);
  `v68_lint_design.py` PASSes on `design.json`, test suite 52 passed / 4 skipped.
  Frozen 2026-12-28T12:18Z as `initial: V68 rules-in-code, steps 2-3 of PLAN.md`;
  `changed_since_freeze() == []`.
- Next: Step 4 kit build + team data mount (`v68_build_kit.py data`), blindness audit, two-team
  trial; then Step 5 field.
- Step 4 TRIAL: done 2026-12-28. Two-team trial (1 round, 900 s) finished clean, exit 0,
  2026-12-28T13:53Z: preflight PASS; both teams chose distinct, genuine ideas in ~3 min; both
  books valid with zero engine errors (scores -0.72, -0.49 — honest 15-minute numbers); params
  4 and 5 (≤5 kept); NOTES.md of both teams shows the era test was actually worked; overlap
  check ran (`overlap-r1.json`); gate refused nothing. Lanes: `~/.desk-lab/trial/`, console
  `tournament/top40-v68/private/trial-console.log`. Kit blind-audit green before the trial
  (staged kit has no seal dates, no ids; mounts stop at the visible boundary).
- Next: Step 5 field (12 teams × 3 rounds, ~15 h). Run it after the live V67 field ends —
  both fields share CPUs 0/19 and wall-clock rounds must not be distorted.

## 11. Stage separation (found at Step 4, 2026-12-28)

`v67_jail.STAGE` is `~/.book-lab` and `prepare()` replaces `STAGE/kit` **in place** whenever the
repo kit changes digest. V67's field was live: a V68 trial on the shared path would have swapped
V67's running teams' kit mid-round. V68 therefore runs on its own neutral stage:
`v68_jail.STAGE = ~/.desk-lab` (venv/python copied from `~/.top40v65-stage` by `_toolchain`,
data mounts rebuilt from the same sealed generations, `~/.book-lab` untouched). Rule recorded:
**one live edition, one stage; never run two fields against one stage directory.**
The teams' data mounts were audited sealed-clean: spot weeks end 2020-06-22, futures weeks end
2024-06-17; no manifest, no generation ids, nothing from 2024-07 onward on the mount.

- Step 5 field: 36/36 rounds valid, closed 09:49Z 2026-12-29.
- Sealed verdict: PROVEN 2026-12-29 (private/verdict.json, private/sealed-ledger.json).
