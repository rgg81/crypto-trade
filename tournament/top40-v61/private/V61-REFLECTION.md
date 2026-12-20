# V61 deep reflection — why there was no winner

Organizer-only. Evidence class: `retrospective_screening` (all windows named here are burned;
nothing in this document may be presented as fresh confirmation). Generated 2026-12-20 after the
closed ladder (commit `9f49143b`): IS 0/36 → holdout 0/12 → catchup 0/12, deep-dive 1/12 ablation-
certified. No criteria were tuned after any reveal, in this or any prior edition.

## 1. What actually happened, in numbers

IS field (visible tape, development era, 12 teams × 3 rounds):

- The V61 law is *satisfiable and being learned*: median dev Sharpe r1→r3 rose ≈0.9→1.4, three
  books cleared all 8 walk-forward legs, and failure counts per leg collapsed versus V58 (which
  died 60/72 regime legs field-wide on walls no book could meet). The feedback→repair loop (I4)
  worked exactly as designed.
- Rally capture on the dev tape (5 windows, bar `round(2/3·5)=3`): met by only 8/36 rounds;
  the modal outcome was 1/5. The books fit everything else but chronically under-participate
  rallies in-sample.

Sealed holdout (2025-07-21 → 2026-07-20, 364 days — the first unseen year):

- Mean 1x Sharpe **−1.14** (dev mean of the same books: **+1.07**).
- **10 of 12 books sign-flipped** (dev Sharpe > 0 → holdout Sharpe ≤ 0).
- Correlation between IS-era Sharpe and holdout Sharpe across the field: **0.33** — selection on
  the visible tape is *weakly informative at best* about the next era.
- Generalization blockers: materiality **12/12** (no book produced meaningful excess vs basket),
  rally_participation 11/12, mechanism_consistency 9/12.
- Exactly 1 book was positive all year: team-02 NRV, +2.9%, Sh 0.60, beta −0.04, DD 5.2% — and it
  failed only the 2x-cost legs. It survived; it did not earn.

Sealed catchup (2026-07-27 → 2026-11-24, 4 months):

- The field recovered: mean 1x Sharpe +0.61, 8/12 positive returns (team-11 +4.0%, Sh 2.03).
- The tape contained **exactly one classified rally window** (the Q3 bounce). The rally law
  `capture_windows ≥ round(2/3·1) = 1` demanded every book ride it. **10 of 12 captured 0/1.**
  The profitable ones died there. This is the identical wall that dominated V58's catchup
  (`rally_vol_capture@2026-07-27`) — the same 4-month tape rejected two editions for the same
  single-window reason.

Deep-dive (organizer signal test): 1/12 ablation-certified (team-01 trend r1, +20.4%/yr, CI floor
positive, 80% folds) — and that certified effect went flat (Sh 0.01) in the holdout era. A real
2022–2025 trend edge, dead in 2025–2026. The vol-matched pooled test was inconclusive for all 12
including the certified one — under-powered by design at this horizon, which is itself a finding.

## 2. Why there was no winner — four causal layers

**L1 — The market layer (the proximate cause).** The holdout year is the hardest 12 months in the
entire USD-M perpetuals tape: the 2025-H2 alt-structure break, funding compression and correlation
regime change. Every strategy family in the pool (trend, NRV, carry, vol-breakout, regime-gated MR)
was trained on a 2022–2025 tape whose statistical properties the next era reversed or nullified —
10/12 sign flips is not bad luck, it is a regime discontinuity. Then the catchup tape compressed
"does this book generalize" into *one rally window* that nobody rode.

**L2 — The selection layer (the methodological cause).** With regime shift, IS rank → OOS rank
correlation is ≈0.33: choosing "the best 12 books of 36 measured on visible history" is close to a
coin flip about the next year. Three editions now confirm it (V56's lone holdout pass was chosen
from a differently-fit field and still died at catchup; V58 0/12; V61 0/12). No *window design*
fixes this: any fixed historical window that is hard enough to certify all-weather alpha will
reject honest books, and any window soft enough to pass them is not certifying anything.

**L3 — The feedback layer (a law of our own making).** The V61 rounds told teams the exact gate
path (I4 — deliberately, to kill the V58 opacity problem), and the field responded: books converged
on gate-satisfaction. But the gates certify *conformance to the published law*, not *persistence in
a new era*. Sharpening the feedback necessarily produces fields of excellent law-students. The
holdout then grades a different subject. This is not a reason to make feedback opaque again (V58
proved that path is worse) — it is a reason to change what the feedback trains toward (see P4).

**L4 — The clock layer (why *this* edition could not, in principle, produce a qualifier).** The
ladder demands a book that passes holdout AND catchup. Those windows are now burned — not
participant-visible, but statistically spent: three editions have been selected against them
organizer-side, and the market segment itself only ever produced one near-miss (V61 team-02 at 1x;
V56 team-12 once). The pool at 5,400-second round budgets, ≤45% net, 2x-cost-doubtful margins,
generates thin all-weather candidates; the remaining *historical* evidence can screen them but can
no longer certify any of them. Under our own evidence-class law, only forward time can do that.

## 3. What V61 proved about itself (the fixes worked; the failure moved)

- I1 feasibility-before-freeze: the law was satisfiable by causal witnesses at freeze time — and
  the field's IS behavior matched (3 books 8/8 WF legs vs V58's structural wall).
- Dual rally bars + footprint floor + crash-like waiver: gate gaming did not reappear; the
  shrink-to-nothing loophole stayed shut while books still passed chop/crash legs honestly.
- I4 exact-gate feedback: convergence improved measurably r1→r3 across the field (mean +0.3 Sh),
  with zero opacity complaints.
- not_run/coverage hard-fail, blindness audits, kit 33-file PASS, sealed-window authority checks:
  all held through field + both reveals; every refusal we saw (the `--all-teams`-less first holdout
  attempt) was the machine correctly protecting the protocol.
- Conclusion: **V61's 0/12 is the first edition where "no winners" is a market/evidence finding
  rather than a rules bug.** That is the whole point of the V27 spine, demonstrated.

## 4. Counterfactual discipline (checking we are not rationalizing)

- *Is this just a hard window?* Partly — but the signature repeats across three independently-
  built fields (materiality failure in 2025-H2 tape; non-participation in the 2026 single rally).
  Convergence of failure modes across editions is evidence about the market, not the field.
- *Would a looser law have produced a qualified book without regret?* The only books one could
  "rescue" by tuning are exactly the ones the burned windows already falsified — any such tuning
  is overfitting the grader to survivors, forbidden by the frozen-criteria rule (correctly: do
  NOT weaken rally/materiality gates to let V61 books pass).
- *Was anything leaked or burned accidentally?* Blindness audits, kit audit, emission guards and
  lane logs show clean; sealed windows never entered participant-visible artifacts; the reuse
  disclosure was present at freeze.

## 5. Next-edition brief (V62+), in priority order

P0 — **Stop asking spent history to certify.** Restructure the ladder: IS gates remain the
    qualification filter; sealed-window results become *reported evidence*, not the promotion
    decision; promotion authority moves to the forward paper clock with a pre-committed horizon
    (e.g., 6 months, ≥2 regime segments observed, parity + no-kill-switch conditions published at
    desk creation). This aligns the tournament with its own evidence-class law instead of fighting it.

P1 — **Minimum-window law for every regime gate.** Any rule of the form `capture ≥ round(f·n)`
    is only admissible with `n ≥ 3` observed windows; with n<3 the scorecard reports
    `underpowered` and the phase verdict must not hinge on it. Two editions died on one coin-flip
    window in catchup; that is a statistical defect of our law, independent of the market.

P2 — **Score regime-conditionality as a first-class property.** Three editions say all-weather
    books in this pool are ~nonexistent. Replace "must be good everywhere" with per-regime excess
    profiles + an explicit persistence test (does the book's edge survive *sign* across ≥2 of 3
    regime segments?), and let the ladder qualify *conditional* books with published regime tags
    rather than never qualifying anyone.

P3 — **Make ensemble formation reachable.** Stage-2 formation has now failed twice (0 legs).
    The family-diversity law is fine; the *eligibility* bar (must pass era-killing gates first)
    starves it. Let legs form from IS-era scorecard passes, and let the ensemble itself face the
    sealed/forward test — the V58 ensemble simulation showed diversification was the most
    promising object we measured, and it is currently unreachable by law.

P4 — **Train against regime breaks, not just within them.** Rotate each team's walk-forward folds
    so at least one visible sub-era ends in a documented regime transition (2025-H2 shape), and
    feed per-regime decay (not just pass/fail) in the round feedback. The feedback loop is proven
    (L3) — point it at robustness instead of conformance.

P5 — **Fix the power budget of the signal tests.** Vol-matched pooled tests were inconclusive on
    the one certified book; report achieved power per horizon and either lengthen blocks/folds or
    stop quoting the test in decision language.

P6 — **Keep everything that worked.** Feasibility-before-freeze, dual rally bars, footprint floor,
    crash-like waiver, exact-gate feedback, not_run hard-fail, blindness/kit/authority machinery,
    fixed-calendar reuse disclosure — no reversions.

P7 — **Let the paper clock be the headline.** The three live desks (V56 team-12, V56 team-11, V58
    team-11) are now the tournament's real certification engine; their forward tape is the only
    unburned evidence that exists. Keep them running, keep V61's best watchlist (team-01 r1 trend,
    team-02 NRV) documented here for a future discretionary desk *only if* heuristics change —
    no desk was created for V61 by organizer decision (2026-12-20: "leave it, no winners this time").

## 6. One-paragraph answer to "why no winners?"

Because the ladder asks for a creature three years of tape now say does not exist in this pool:
an all-weather, cost-durable, rally-participating book under a 45% net cap. V61 fixed every way
the grader was previously wrong — satisfiability, opacity, gameability, blindness — and the field
responded with genuinely better books that cleared the IS law with real certified alpha; then the
unseen 2025-H2 era reversed 10 of 12 of their signals, and a single uncaptured 2026-Q3 window —
the same window that sank V58 — rejected the profitable remainder. The gates refused them because
the world changed under their training tape and our history-division clock can no longer observe
anything the editions haven't already spent. The correct response is not looser gates; it is a
ladder that stops certifying generalization from burned windows and starts measuring it in forward
time (P0–P4).

— organizer, 2026-12-20. Cross-ref: `V61-FIELD-CLOSEOUT.md`, `is-report.md`,
`holdout-field.json`, `catchup-field.json`, `deep-dive-sealed-ranking.json` (same directory),
V58 `V59-IMPROVEMENTS.md`, V27 reflection §3 (`top40-v16/NEXT-EDITION.md`).
