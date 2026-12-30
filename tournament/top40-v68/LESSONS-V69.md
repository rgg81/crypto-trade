# V68 reflection and the V69 plan — lessons from the first PROVEN verdict

Date: 2026-12-30. Author: organizer agent (V68 track). Authority: Roberto.
Evidence base: `private/verdict.json`, `private/sealed-ledger.json`, `PAPER.md`,
`state/top40v68/sealed/`, the field results, and external literature (appendix C).
Non-negotiable carried in full: the sealed 2-year holdout + sealed 6-month historical
catchup. Everything else here is changeable.

---

## 0. One page

V68 was the first edition under the Roberto law (seal = past data only) to render a
verdict, and it rendered one: **proven**, t 2.20 vs luck 2.09, five books joined a
combined allocation, the combined book holds Sharpe 1.38 over 104 sealed weeks and 1.51
over 25 sealed catchup weeks, and it is now on a paper desk that must reproduce the
verdict equity to 1e-9 or refuse to print numbers.

The reform worked. But the same data says the *visible* part of the tournament is
nearly worthless as a predictor — visible ranking correlated **-0.17** with sealed
holdout Sharpe, and the visible top-6 produced only 2 of 5 joined books. V69's job is
not to protect the seal (it is proven to work); it is to (a) make the visible game
select for what actually generalizes, (b) make the luck line honest about trials and
correlation, (c) exploit the one free signal V68 surfaced — stability inside the
holdout itself — and (d) institutionalize the data-lifecycle laws the paper desk
discovered the hard way.

---

## 1. What V68 proved, with numbers

| fact | value |
|---|---|
| field / rounds | 12 teams, 3 rounds, 36/36 valid rounds |
| joined / failed | 5 joined, 7 failed |
| combined t vs line of luck | 2.197 vs 2.091 — margin of 0.11 |
| combined Sharpe | holdout 1.382, catchup 1.513 |
| totals (unscaled / scaled 3.1x to 10% vol) | holdout +11.6% / +39.3%, catchup +2.2% / +7.0% |
| max drawdown | 8.3% (holdout), 4.0% (catchup) |
| conditions at 10% vol | crash +13.3%, flat +10.5%, rally +19.1% |
| members/shares | t06 44.6%, t08 29.0%, t03 17.6%, t04 4.6%, t02 4.1% |
| paper desk | seam 2026-12-28T00:00Z, parity 5/5 <1e-9, class `paper`, live cron |

Rank correlation, visible round-3 score vs sealed holdout Sharpe (n=12):
**Spearman -0.168, Kendall tau -0.212**. Visible top-6: 2 joined. Visible bottom-6:
3 joined. The two best seal survivors (t06 +1.30, t08 +1.13) were visible rank 10 and 8.

Which *visible* metrics did carry signal (Pearson vs sealed Sharpe):

| visible futures metric | correlation |
|---|---|
| net_to_gross (cost efficiency) | **+0.50** |
| unique Sharpe | +0.27 |
| sharpe | +0.12 |
| turnover | -0.07 |
| volatility | -0.26 |
| drawdown | **-0.42** (shallow visible DD predicted *worse* holdout) |

Split-half of the sealed holdout per joined book (H1/H2 Sharpe):

| book | H1 | H2 | survived catchup (which is H3) |
|---|---|---|---|
| team-06 | +1.17 | +1.50 | +3.6% |
| team-08 | +1.60 | +0.77 | -0.2% |
| team-03 | +1.64 | -0.20 | +1.8% |
| team-02 | +0.95 | -1.61 | +5.1% |
| team-04 | +0.47 | -0.09 | +3.5% |

Only the two books positive in *both* halves stayed strong when the catchup arrived —
and they carried 73.6% of the allocation, which is where the catchup Sharpe of 1.51
came from. The risk-parity-by-full-window-vol weighting got this right *by accident*;
V69 should get it right by rule (P2).

Cross-book hourly-return correlation: joined members ρ̄ = 0.37; whole field ρ̄ = 0.45 →
effective independent trials N_eff ≈ 7.1, not 12. The line of luck was computed
analytically; the honest version needs the field's own correlation structure (P1).

---

## 2. Lessons (evidence → rule)

**L1 — The seal is the only authority; visible ranking is an eligibility screen, not a forecast.**
ρ = -0.17 is the proof. Rule: never let a visible score's *level* imply sealed
expectations in any report; visible rounds certify seriousness (valid weeks, cost
efficiency, activity, trade breadth), the seal decides truth. (Already law — now with a number.)

**L2 — The gate passed, but barely, and the luck line is mis-specified.**
t 2.20 vs 2.09 with 12 books that pairwise-correlate at 0.45 means the *effective*
field is ~7 books; the analytic line is an approximation in both directions. Rule:
compute the line empirically (bootstrap the max over the actual candidate structure)
and report a continuous confidence (DSR-style probability), keeping the binary gate.

**L3 — Stability inside the holdout predicts the catchup better than the holdout mean does.**
t02/t03's H2 decay foreshadowed their marginal catchup contributions; t06/t08's
both-halves strength foreshadowed the combined catchup Sharpe. Rule: weakest-half is
the risk input, not full-window vol.

**L4 — Cost efficiency is the visible trait that actually travels.**
net_to_gross +0.50 vs sealed Sharpe; the leaders' shallow drawdowns (-0.42) were
recency-fit, not robustness. Rule: score what travels, teach it in RULES.md.

**L5 — Live metadata ages backwards, and it will get worse every edition.**
The paper desk burned six cycles when a weekend of upstream data dropped 183
terminations into the already-verdicted window (40 with last_real_bar before the
seam), silently rewriting forced-exit history. Bars and 1m events were byte-identical;
only the lifecycle table moved. Rules, now proven and to be library law, not edition forks:
(a) appends for paper use `--frozen-past-weeks`; (b) lifecycle tables are frozen to the
sealed parent for the past, forward-only additions after the seam; (c) any table rewrite
in a desk copy re-canonicalises the manifest and carries its own store id; (d) sealed
parents never take appends — desk-local hardlink overlays only.

**L6 — Rehearse the code that touches the seal *before* it touches the seal.**
The first verdict launch died on a pandas-3 `Series.to_parquet` removal. We proved
(no ledger entry ⇒ no burned window) by luck of ordering. Rule: a dry-run of the exact
verdict code path on a *visible* sub-window, writing the same parquet shapes on the same
interpreter, is a pre-flight gate for opening the sealed budget.

**L7 — One-shot-per-part caching turned a 6.5h gamble into a resumable run.**
Keep it; extend it to run the 24 replays in parallel on the assigned CPUs (halves the clock).

**L8 — Paper parity-or-refuse earned its keep immediately.**
It is what *found* L5. Any desk that replays a frozen book must re-prove its seam
equity every cycle, forever. This is now the best anti-regime-drift instrument we own:
it detects store-rewrites, toolchain drift, and data-aging in the same check.

**L9 — The field is sparse in real skill, and that is the point.**
5/12 joined; across V65 (2 advanced from the same era), V66 (0 proven), V67, V68: of
~48+ sealed books program-wide, only single digits have cleared. Do not tune gates to
raise the hit-rate; raise the quality of what teams build instead (P3/P4).

**L10 — Blindness held, and costs little: the V68 kit's era curriculum produced books
that were diverse enough to correlate at only 0.37.**
Keep everything: blind starts, own-lane curves only, frozen design before feedback,
no leakage of organizer artifacts.

**L11 — Disk and clock discipline.**
The edition's whole stage (~10.5G) was disposable at verdict time; verdict artifacts
must live in git-tracked `private/` copies (state/ is gitignored); paper stores are
hardlink overlays (one physical copy). Rule: clean stage dirs at verdict, commit copies
of verdict/ledger, keep the desk store edition-local.

---

## 3. V69 priorities

**P0 (law, unchanged):** sealed 2y holdout + sealed ≥25-week historical catchup, both
inside the existing tape; one-shot sealed ledger keyed by book+design hashes; teams
blind; criteria frozen before feedback; paper only after verdict; sealed-historical and
forward-paper evidence never mixed in a claim.

**P1 — Honest luck line.** *(changes verdict math, never verdict windows)*
Empirical line: bootstrap the max combined-t over the field's actual correlation
structure (sign-flip + block-permutation of candidate curves on the visible folds; the
seal is never used to build the null). Report per-book and combined DSR-style
probability (needs trials count + skew/kurt + N_eff — all computable from what we
already store: `attempts` per round is already in result.json). Binary gate unchanged;
confidence becomes continuous, so "proven by 0.11" is legible as what it is.

**P2 — Weakest-half risk rule.** *(uses the seal's existing data more, not more seal)*
Split the sealed holdout into two frozen halves at design time. Member shares ∝
1/vol × min(H1,H2)-Sharpe haircut; a book negative in either half is capped, not joined
at full weight. Retrospective on V68 data: this re-weights the same five members toward
t06/t08 (73.6% → ~85%) — the exact books that carried the catchup. Confirmation stays
where it belongs: V69's own seal.

**P3 — Generalization scoring for visible rounds** *(the -0.17 fix; V27 priority 2 finally done)*.
Replace worst-fold score with: min unique-Sharpe across the five eras (era-balanced,
punishes recency-fit) + net_to_gross credit - turnover penalty - shallow-drawdown
bonus (DD is now a risk-limit, not a quality signal). Validate the new score
retrospectively against V68's sealed outcomes before freezing (labelled retrospective
screen; its confirmation is V69's seal itself). Publish the reasoning in RULES.md —
teams should know *why* smooth-and-cheap travels and fast-and-deep does not.

**P4 — Mandatory null test per submission** *(V27 priority 4, now mechanized)*.
Every final book ships with a kit-generated placebo: same positions logic on the team's
own shuffled-date tape (organizer supplies the shuffle in the kit; no leakage). Actual
visible Sharpe must sit in the null's 95th percentile tail. Kills noise-fit before a
sealed slot is consumed; costs one extra visible replay per team.

**P5 — Diversity budget for the combined book** *(V27 priority 3)*.
Members selected in seal-rank order with a cap: skip candidates with ρ > 0.6 against
already-accepted members (V68 max pair was 0.48, so the cap would not have bound —
cheap insurance for correlated fields). Family tag declared blind-at-round-1; the
verdict report includes the field's correlation matrix (post-seal, education only).

**P6 — Capacity and squeeze reporting.** *(external evidence: crypto strategy median
capacity ~$39k at a 10%-of-ADV cap; hourly much worse)*.
Verdict adds: max position / 20-day-ADV at the 10%-vol scale, funding-spike condition
quarter, and a paper-sizing rule ≤25% of measured capacity. Books that only work at
toy scale stay PROVEN-but-small; we stop pretending a Sharpe is size-free.

**P7 — Promotion clock: never promote at a peak; measure the seal→paper conversion.**
External evidence (structured-strategy study; the three-ledger desk post-mortem) shows
the killer hop is selection-at-a-local-peak, not execution. V69 paper law: promote on
the completed verdict (as in V68), never on recent streaks; run a CUSUM of realized-vs-
verdict-expected daily returns with pre-registered retirement triggers (e.g. 6-month
rolling z < -1.5, or forward DD > sealed DD → freeze + report). The V69 closeout must
state the V68 desk's forward record — seal→paper conversion is the program's central
unmeasured constant, and this is the edition that starts measuring it.

**P8 — Sealed-run preflight + parallelism.** Dry-run rehearsal of the verdict codepath
on visible sub-windows (same writes, same interpreter) is a launch gate (L6). Replay
parts in parallel across the assigned CPU pair; target verdict clock ≤3h from field close.

**P9 — Library-ize the data-lifecycle laws** (L5): `--frozen-past-weeks` and the
lifecycle freeze become defaults in the shared paper-continuation path, not per-edition
forks; stamp an epoch hash of every lifecycle table into the sealed manifest at verdict
time so any future append can be diffed against what the seal actually saw.

**P10 — The canary lane.** *(bold, organizer-side, blindness-safe)*
V69 adds one organizer-authored decoy book, deliberately overfit to be the visible
field's star (tuned on early windows, praised by the old score). Its expected fate is
sealed failure; if it ever *joins*, the seal machinery is broken and every verdict is
suspended pending audit. One replay per edition to validate the instrument that
validates everything else. (V66's 40-random-books control is the same idea for the
allocation axis; keep both.)

**P11 — Shadow regime throttle on the paper desk only.** *(literature: regime models as
alpha-timing fail; as a risk-throttle they cut DD ~40% at equal Sharpe)*
V69's desk runs a shadow copy of the combined book with a vol-state risk throttle,
purely as forward evidence. No sealed verdict may use regime-conditional tuning until
the shadow record justifies it — otherwise we are just adding trials (P1 math punishes that).

**P12 — Clock and hygiene.** Field ≤3 rounds (ROSTER/ROUND law), research-first clock
(V17/V64 law), stage dirs cleaned at verdict (L11), verdict artifacts copied into
`private/` and committed, lint of design.json before any paid work (V17 conformance gate).

---

## 4. Rejected / do-not-revisit

- Forward-calendar gates (wait for future data to classify) — rejected by Roberto 2026-12-28; the seal is history.
- Direct-to-paper shortcuts; paper authority permits no real orders and no capital.
- Tuning any gate to make a past failure pass; retrospective screening is labelled and never called confirmation.
- A/B'ing two visible-scoring variants across the field "to see which predicts better" — breaks frozen-criteria blindness and doubles the incentive distortion. V69 validates P3 retrospectively and lets the seal confirm it.
- Per-team post-catchup refits; one-shot means one-shot.
- Duplicating market data per edition; the shared repo and its generation law stand.

---

## 5. Cross-edition ledger (same tape, same law, different choices)

| edition | verdict | key fact | what it taught V69 |
|---|---|---|---|
| V65 | not proven (2 books advanced ~+0.60) | ran doubled costs; a book died on the pre-fixed crash rule | frozen gates bind, even expensively |
| V66 | positive, not proven (spot era) | beat 40 random books (max +0.13) but missed t-bar; visible↔hidden-universe rank flips | random-controls cheap and keep; hidden *universe* is a second seal axis worth reviving later |
| V67 | (other session's verdict) | field closed 12-28; 2017-era data extension originated there | keep the deep-history extension |
| V68 | **proven** | first verdict under the historical-seal law; ρ(visible,sealed) = -0.17; paper desk live | the seal works; everything above is built on this |

---

## Appendix A — carryover scorecard vs the V27 seven priorities

1. walk-forward regime research — done (V67/V68 five eras, 2017 spot).
2. generalization scoring — **open → P3**.
3. strategy-family diversity — **open → P5**.
4. mandatory signal test — **open → P4**.
5. structural anti-overfitting — partial (gap law, ≤3 rounds) → P1/P2 complete it.
6. per-regime alpha vs the basket — done (conditions tables in verdict + paper).
7. robustness-first clock — done (stage reuse, one-shot caches) → P8 tightens it.

## Appendix B — V68 numbers quoted above (reproduce)

`state/top40v68/verdict.json` (t, luck, sharpes, totals, shares, conditions);
field scores: `state/top40v68/field/team-XX/r3/result.json` (`score`, `markets.futures.*`);
sealed curves: `state/top40v68/sealed/{holdout,catchup}/team-XX.parquet`;
paper: `state/top40v68/paper/desk.json`, `cycles.jsonl`, `PAPER.md`.
Rank/correlation math is 15 lines of stdlib+pandas (scratch: v68_lessons.py).

## Appendix C — external sources behind specific priorities

- P1: Bailey & López de Prado, *The Deflated Sharpe Ratio* (JPM 2014) and
  *PBO* (Bailey, Borwein, LdP, Zhu, JCF 2017); N_eff from trial correlation
  (LdP suggestion); worked practitioner demo: interactivebrokers.com/campus
  "One Backtest or Fifty" (200 noise runs: best-of-50 passed DSR in 4.5% ≈ nominal rate).
- P2/P7: Axon Ridge Capital, *Backtest → Paper → Live: Where the Edge Evaporates*
  (2026): promotion at paper peak; three-ledger instrumentation; "promote on causal
  walk-forward distributions, not recent paper performance".
- P6: Open Family Office registry census (Dec 2026): 355 strategies; crypto median
  capacity ≈ $39k at 10%-of-bar participation, hourly crypto ≈ $5.6k; recommends
  square-root impact charging and no-fill-on-zero-volume bars.
- P6/P4: *Can AI Make Money in Crypto?* (arXiv 2609.34510): backtest→paper gap up to
  26pp per method; paper closer to live than backtest on Sharpe (1.91→0.94 avg gap).
- P7: structured-strategy pro-forma decay (arXiv 2604.18821, 1,726 strategies):
  marketed backtests mostly reflect pre-launch factor regime; discount grows when
  launch follows an extreme factor run.
- P3: Arian/Norouzi/Seco (Knowledge-Based Systems 2024): walk-forward the weakest of
  four OOS schemes; CPCV's edge mostly in PBO, effect sizes small — supports "more
  designs, honest multiplicity" over "swap in one magic CV".
- P11: *Enhanced Backtesting for Practitioners* (JPM 2024); multi-strategy alpha-book
  repo (risk-parity beat best sleeve and equal-weight; regime throttle cut DD at
  equal Sharpe, alpha-timing failed).
- L5: Shumway (1997) / Shumway-Warther (1999) delisting-return classics; algoseek
  "what to ask a data vendor" (pipeline survivorship); kiploks crypto survivorship
  checklist ("stable performance across all regimes" is itself a survivorship tell).

## Appendix D — what V69 must not lose

The five things that made V68 the first honest success: historical seal with one-shot
ledger; frozen design + blind lanes; era-diverse tape deep enough to include 2017-2018;
a combined-book rule that never touches the catchup to set weights; and a paper desk
that can refuse to speak. Everything in §3 builds on exactly those.
