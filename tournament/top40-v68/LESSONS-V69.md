# V68 reflection and the V69 plan — adversarially revised (v2)

Date: 2026-12-30. Author: organizer agent (V68 track). Authority: Roberto.
v1 was reviewed by an independent adversarial reviewer (subagent, same day) which
falsified three of my claims and refuted two priorities using the sealed data itself.
Every reviewer claim marked [verified] was then independently reproduced by me from the
cached sealed curves (`scratch/v69_check.py`, `scratch/v69_luckmc2.py`) — no new sealed
replays were run for this revision. Changelog vs v1: Appendix E.
Non-negotiable carried in full: the sealed holdout + sealed historical catchup.

---

## 0. One page

V68 was the first edition under the Roberto law to render a verdict, and it rendered
one: **proven under the frozen rule** — t 2.20 vs an empirical line of 2.09, five of
twelve books joined, catchup Sharpe 1.51. What that genuinely proves is the *process*:
the seal, the one-shot ledger, frozen criteria, blind lanes, and a paper desk that
refuses to speak unless it reproduces history to 1e-9 — all demonstrated in production.

The result itself must be stated with its fragility. [verified] The share rule
(size ∝ unique-Sharpe / vol) was inherited in code from V66 and applied unchanged; under
that frozen rule the combined holdout t computes to 1.95, under naive 1/vol weights 1.63,
under equal weights 1.46 (line: 2.09; luck-line seed noise: only ±0.04 across seeds
68-70 [verified]). The margin over the line is therefore a property of the weighting
rule as much as of the books — and that rule was itself chosen across editions after
earlier seals were seen. The honest forward anchor for the combined book is the
prequential number — weights fit on the first holdout half, evaluated on the second:
Sharpe **+0.43** [verified], not the descriptive 1.38. That is what the paper desk is
now measured against.

v1 also carried a narrative that its own cited data refutes: "stability inside the
holdout predicts the catchup". It is anti-predictive — min-half weights *lower* the
catchup Sharpe (1.48→1.31 [verified]) and correlate -0.38 with it (n=5 [verified]);
t08, one of the two stability poster-children, has the *worst* catchup Sharpe of all
members (-0.16 [verified]). Central new lesson (L12): **do not spend a seal twice.**

---

## 1. What V68 demonstrated, correctly described

| fact | value | caveat |
|---|---|---|
| field / rounds | 12 teams, 3 rounds, 36/36 valid | — |
| joined | 5/12 | join bar = holdout Sharpe>0 + unique>0 + safety checks [verified in `joins()`]: a *participation* bar, not a skill bar |
| verdict | t 2.197 vs line 2.091 | the line is an empirical 1000-tournament block bootstrap [published run reproduced to 4 dp]; weight-rule choice moves t by ~0.5, seed noise by 0.04 |
| shares | t06 44.6, t08 29.0, t03 17.6, t04 4.6, t02 4.1 [verified exact] | reproduce w ∝ unique/vol — a frozen Sharpe-tilted rule, not "risk parity by accident" (v1 was wrong) |
| holdout / catchup Sharpe | 1.38 / 1.51 | descriptive, full-window; prequential anchor +0.43 [verified] |
| totals (scaled ~3.1× to 10% vol) | +39.3% / +7.0% | |
| conditions at 10% vol | crash +13.3, flat +10.5, rally +19.1 | |
| paper desk | seam 2026-12-28; parity 5/5 <1e-9; class `paper` | the strongest new instrument |

Visibility, measured honestly: visible round-3 score vs sealed holdout Sharpe ρ = -0.17
(Spearman), permutation p ≈ 0.6 — at n=12 this is **not distinguishable from zero**.
The correct reading is weaker than v1's: the visible game has no *measurable* predictive
content for the seal at this field size, and no single visible metric survives noise
accounting (best: net_to_gross +0.50, permutation p = 0.10; with ~6 candidate metrics at
n=12 the expected best |ρ| under pure noise is ≈ 0.5). v1's "what travels" table is
noise-level and is retracted as a finding.

Split-half per member [verified]: t08 (H1 +1.46, H2 +0.70) is the worst catchup book
(SR -0.16); t02 (H2 -1.76) is among the best (+1.45). The v1 story was a
weighted-share accounting artifact resting on five points.

Premise honesty (reviewer's, accepted): holdout+catchup are one contiguous 30-month
slice of one tape, and the program iterated designs across V65-V68 while seeing
overlapping seals. Editions are not independent trials. The seal still means something
— teams never saw it — but organizer-side claims must be deflated for the program's own
repeated looks (P1), and the windows age (L13).

---

## 2. Lessons (corrected; evidence → rule)

**L1 — The seal is the only authority; at n=12 the visible game is not a measurable forecast.**
ρ = -0.17, p ≈ 0.6. Visible rounds certify seriousness (valid weeks, costs, activity,
breadth); the seal decides truth. Never let a visible score imply sealed expectations.

**L2 — What threatens a marginal verdict is rule-choice, not Monte Carlo.** [verified]
Line seed noise ±0.04; the weight rule moves combined t by ~0.5 and flips the verdict
under conservative weights. Rule: report verdicts against an enumerated frozen weight
set; upgrades must survive the most conservative member.

**L3 (rewritten) — Descriptive full-window numbers overstate forward expectations; anchor on prequential.** [verified]
H1-fit → H2 Sharpe +0.43 vs +1.02 for the leaky full-window fit. The desk decay monitor
and all promotion language use the prequential anchor.

**L4 — Nothing visible robustly predicts the seal at this field size.** v1's
net_to_gross "+0.50 signal" is the median of noise at n=12. Rule: visible-scoring
changes are hypotheses for shadow-testing, never asserted from 12-point fits;
seal-derived rationale never reaches teams (incentive leakage via prose).

**L5 — Live metadata ages backwards.** (183 terminations after the seal, 40 pre-seam;
bars and 1m events byte-identical.) Laws unchanged: `--frozen-past-weeks`; lifecycle
frozen to the sealed parent for the past, forward-only after the seam; rewritten desk
copies re-canonicalise the manifest and carry their own store id; sealed parents never
take appends. Now library law (P9).

**L6 — Rehearse the code that touches the seal before it touches the seal.** (The
pandas-3 first-launch crash was harmless only because it died before the ledger.)

**L7 — One-shot per-part caching + resumability earned keep.** Extend with parallel
parts on the assigned CPUs.

**L8 — Parity-or-refuse is a data-integrity instrument, not a regime instrument** (v1
over-claimed: byte-replay of a frozen window is definitionally blind to regimes). It
detects data aging, store rewrites, toolchain drift — keep, and say what it does.

**L9 — Real skill is rare and the join bar is weak.** 5/12 joined through Sharpe>0
participation gates; the skill claim lives only in combined-t vs the line, not in join counts.

**L10 — Blindness held at low cost.** Keep: blind starts, own-lane curves only, frozen
design before feedback, no organizer-artifact leakage.

**L11 — Ops hygiene.** Stage dirs disposable at verdict (~10.5G freed); verdict copies
in git-tracked `private/`; desk stores are hardlink overlays.

**L12 (new) — Do not spend a seal twice.** v1's P2/P3 tuned V69 rules on V68's sealed
outcomes — the referee becoming the textbook. Rule: any V69 mechanism motivated by past
sealed results is labelled a pre-registered hypothesis for V69's seal, frozen before
V69's field, and derived from visible data wherever a visible derivation exists.

**L13 (new) — Seals age.** V65-V68 verdicts share tape; repeated organizer iterations
erode freshness. V69 advances the tape end, shifts both seal windows forward
(append-only generation law intact), and no window renders more than one rule-set verdict.

---

## 3. V69 priorities (revised)

**P0 (law, unchanged):** sealed holdout + sealed historical catchup, one-shot ledger,
blind teams, criteria frozen before feedback, paper after verdict only, sealed-historical
vs forward-paper evidence never mixed.

**P1 — Rule-robustness law + program trial accounting.** *(replaces v1 P1, whose premise was false)*
The luck line is already an empirical, correlation-aware bootstrap [verified] — keep it,
raise tournaments to ≥50k, keep seed/block pre-declared in design.json (V68: 1000/28/68
[verified]) and publish the line's MC error. New: a verdict is PROVEN only if combined t
exceeds the line under the *most conservative* of an enumerated frozen weight set
{uniq/vol, 1/vol, equal}. Under this law V68 would read "positive, not proven" (1.95 /
1.63 / 1.46 vs 2.09) — the accurate statement; the published verdict stands because the
rule was frozen, and this note is its disclosure. New: design.json carries the
organizer's cumulative rule-trials on this tape (editions × weighting/scoring variants
tried), so deflation covers the program, not just the teams.

**P2 — Kill the min-half rule; ship the disclosure instead.** [verified refutation]
Min-half weights degrade the only clean out-of-sample statistic (catchup SR 1.48→1.31)
and correlate -0.38 with the thing they were supposed to predict. Replacement: every
verdict report carries the prequential number beside the descriptive Sharpe, and the
paper desk monitors decay against the prequential anchor (~0.43 here), never 1.38.
Zero new knobs; the leak is named, not exploited.

**P3 — Visible scoring: one simple frozen rule + invisible shadow A/B.** *(replaces v1 P3)*
Freeze one transparent rule (era-minimum unique Sharpe; no fitted penalty coefficients)
as the visible score; run the old worst-fold score invisibly on the same curves; publish
ρ of each vs the V69 seal post-verdict. This turns scoring into the first honest
experiment the program needs: does ANY visible metric have power to predict a seal at
n=12? If none does (L1/L4 are the current prior), shrink the visible game to a
conformance screen and stop pretending it measures quality. No seal-derived rationale
is published to teams.

**P4 — Placebo null: report, do not gate.** A gate on visible-Sharpe-vs-shuffle-null
would filter on a statistic with ρ ≈ 0.12 to the seal — it cannot select survivors, and
adds a 95th-percentile knob plus a seed-reroll policy. V69: every book reports its null
percentile (cheap distributional hygiene, later meta-analysis); joining never depends on it.

**P5 — Diversity cap, pre-registered; family tags cut.** Keep the ρ ≤ 0.6
skip-cap on combined-book membership (V68's max pair 0.48 — non-binding insurance).
Family tags feed no rule → pure blindness surface; cut.

**P6 — Capacity as a stated report, not a sizing rule.** Paper carries no real orders
(law), so capacity cannot bind anything there. Verdict reports max position / 20-day ADV
at explicit reference AUMs ($100k and $1M) plus a funding-spike condition quarter.
External census (crypto median capacity ≈ $39k at 10%-of-ADV) makes this mandatory
reading for any future live decision. Capacity never softens nor rescues a verdict —
"proven-but-small" stays out of the vocabulary.

**P7 — Seal→paper conversion as the program KPI, anchored right.** *(revised)*
Per-member forward desk Sharpe vs its prequential anchor, pooled across editions
(≈5 books/edition; n≈10 by V70, 15 by V71) with a pre-registered stopping rule: if
pooled forward < 0.3× prequential by desk-month 12, all program claims downgrade from
"proven" to "not refuted" everywhere. Desk retirement triggers use basket-relative
drawdown (a regime event is not alpha death), and promotion never happens on a streak —
external evidence says the killer hop is selection at peaks, not execution.

**P8 — Sealed-run preflight + parallel replays.** Unchanged and unanimous: dry-run the
exact verdict code path (same writes, same interpreter) on visible sub-windows before
opening sealed budget; parallelize parts; verdict clock ≤3h from field close.

**P9 — Data-lifecycle library law + seal epoch stamps.** *(kept — the best item in v1)*
Frozen-past-weeks and lifecycle-freeze move into the shared paper-continuation path as
defaults; at verdict time the design seals an epoch hash of every lifecycle table so any
future append diffs against exactly what the seal saw.

**P10 — Kill the tuned canary; build the random-control bench.** *(review-verified)*
A tuned decoy needs unbounded seal replays to validate (each laundered by the one-shot
ledger), holds ~1/3-per-edition false-suspension authority, and its visible curve is
leaked incentive design inside a blind field. V69 instead runs K=40 synthetic no-skill
books through the same sealed pipeline each edition (V66 precedent, 40× the resolution):
seal-machinery sanity check, empirical null floor for P1, no veto power.

**P11 — Regime throttle: a free shadow column at most.** Compute the vol-state throttle
variant inside the existing desk cycle only if it costs no extra replay; delete any
"shadow record justifies sealed-mechanism change" language — 1-2 regime events per
30-month tape never justify anything at this cadence.

**P12 — Clock and hygiene.** Unchanged: ≤3 rounds, research-first clock, stage cleanup
at verdict, verdict copies committed to `private/`, design lint before paid work.

---

## 4. Rejected / do-not-revisit

- Forward-calendar gates (Roberto, 2026-12-28); direct-to-paper; gate-tuning to raise
  hit-rates; per-team post-catchup refits; per-edition data duplication;
  regime-conditional tuning inside sealed verdicts.
- **Publishing seal-derived metric rationale to blind teams (v1 P3 would have).**
- **Adopting any V69 rule whose design input is a past sealed outcome, unless labelled
  and pre-registered as a hypothesis for V69's seal (L12).**
- **A canary lane with suspension authority (v1 P10).**
- **Dual visible scores as gates** — shadow A/B only.
- Retrospective screening is legitimate and stays labelled; it is never called confirmation.

---

## 5. Cross-edition ledger (one tape, four looks — the program's real multiplicity)

| edition | outcome | notes for the trial register |
|---|---|---|
| V65 | 2 advanced (~+0.60), not proven | doubled costs; pre-fixed crash rule bound as written |
| V66 | positive, not proven; beat 40 random books (max +0.13) but missed the t-bar | random controls validated; hidden-*universe* split is a second seal axis worth reviving |
| V67 | field closed; verdict owned by the other session | 2017-era data extension originated there — keep |
| V68 | proven under the frozen rule; margin rule-dependent (§0) | organizer iterations on overlapping windows now count as program trials — P1's register starts here |

---

## Appendix A — V27 seven priorities, status after revision

1. walk-forward regime research — done. 2. generalization scoring — reframed as the
shadow experiment (P3), no fitted claims. 3. family diversity — P5 (trimmed).
4. signal test — P4 (report-only). 5. structural anti-overfitting — P1/P2.
6. per-regime alpha vs basket — done (conditions). 7. robustness-first clock — done, P8 tightens.

## Appendix B — reproduction

All [verified] numbers come from `scratch/v69_check.py` (share exactness; weight-set
t table; min-half refutation; per-book halves and catchup Sharpes; prequential) and
`scratch/v69_luckmc2.py` (line reproduced to 4 dp at seed 68; ±0.04 across seeds).
Both read only the cached sealed parquets — no new sealed replays. Reviewer's script:
`scratch/v69_attack.py`; review transcript:
`~/.hermes/cache/delegation/live/deleg_062df6e2/task-0.log`.

## Appendix C — external sources

- Axon Ridge, *Backtest → Paper → Live* (2026): peak-selection decay; three-ledger
  instrumentation → P7 anchoring (its "paper ledger flipped negative at promotion" is
  exactly the prequential-vs-descriptive gap).
- Structured-strategy pro-forma decay, 1,726 strategies (arXiv 2604.18821): marketed
  backtests reflect pre-launch factor regime; discount grows after extreme runs → P7.
- Open Family Office capacity census (Dec 2026): crypto median ≈ $39k at 10%-of-ADV,
  hourly ≈ $5.6k → P6.
- *Can AI Make Money in Crypto?* (arXiv 2609.34510): backtest→paper gaps up to 26pp;
  paper closer to live than backtest on Sharpe → P7 staging.
- Bailey & López de Prado DSR/PBO papers → P1's multiplicity register (our bootstrap
  already implements the correlation-aware part [verified]).
- Arian/Norouzi/Seco (KBS 2024): walk-forward weakest of four OOS schemes; CPCV edge
  small and partly an averaging artifact → supports shadow-A/B over magic-CV swaps.
- Shumway (1997/1999) + crypto survivorship guides → L5.

## Appendix D — what must not be lost

The seal windows and one-shot ledger; the frozen design; blind lanes; the combined-book
rule that never touches the catchup to set weights; parity-or-refuse paper; the
random-control lineage (V66 → P10). The epistemics get stricter; the plumbing ships untouched.

## Appendix E — v1 → v2 changelog (adversarial-review outcome, kept on record)

Overturned by the reviewer and reproduced by me: "risk-parity by accident" (rule is
uniq/vol, exact); "the luck line is analytic / needs correlation" (it is already a
correlation-aware block bootstrap; margin is rule-choice, not MC); "stability predicts
the catchup" and the min-half priority (anti-predictive; t08 worst catchup); the
"net_to_gross travels" finding (p = 0.10, noise-level at n=12); the canary lane
(unbounded seal validation + veto risk + blindness leak); "parity-or-refuse detects
regime drift" (it cannot, by construction); the PROVEN headline framing (upgraded to
"proven under frozen rule, rule-dependent margin, prequential anchor ~0.43").
Kept: preflight (P8), lifecycle library law (P9), hygiene (P12), diversity cap trimmed
(P5), capacity reporting reframed (P6), promotion-never-at-peak + conversion KPI (P7);
new: L12 do-not-spend-a-seal-twice, L13 seal aging, prequential disclosure (P2),
shadow-A/B scoring (P3), random-control bench (P10), program trial register (P1).
