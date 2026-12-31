# V73 — "The Long Exam"

Goal (Roberto, 2026-12-31): models that perform well in ALL market conditions. Generalization is
the key. Two and a half years stay hidden at all cost — holdout and catchup are not negotiable.
Fresh mechanism; no obligation to reuse other editions' ideas; modern finance engineering welcome.

## 1. The two lessons this design is built on

- V68 (seal AFTER the training tape): PROVEN under its frozen rule — t 2.20 > line 2.09.
- V71 (seal BEFORE the training tape, inverted): NOT PROVEN — every weight set positive but
  t 1.41 < 1.91, and rho(visible score, sealed result) = −0.23: what looked good on the visible
  tape actively anti-predicted the seal. V68's average-style score had rho −0.17.

Conclusion 1 — the arrow of time matters. A live desk only ever trades the FUTURE of its
training data. V73 returns to forward chronology: teams design on 2021-2024, the seal is
2024-2026, the desk (if ever) trades 2027 onward.

Conclusion 2 — a solo performance number on the visible tape does not measure generalization.
V73 therefore scores STRUCTURE, not height: consistency across time-folds, survival under
stress, and no catastrophic season. The visible score is a training signal for the teams; the
verdict is decided only by the sealed windows, exactly once.

## 2. Calendar (frozen before any feedback; the seal is spent once)

| part | window | what it is |
|---|---|---|
| spot (graded) | 2018-04-16 → 2020-06-29 | the intro market: 2018 bear, 2019 range, Mar-2020 crash, DeFi-summer start |
| futures mount | 2019-09-30 → 2024-07-01 | everything a team may see (full USD-M history up to the cut) |
| futures (graded) | 2021-01-18 → 2024-07-01 | 180 weeks = 5×36, every week 40/40 coins: the mania, May-2021 crash, LUNA, FTX, the winter, the ETF run |
| SEALED holdout | 2024-07-08 → 2026-07-06 | 104 weeks: blow-off top, spring flush, summer rally, autumn cascade, the 2026 bleed |
| SEALED catchup | 2026-07-13 → 2026-12-28 | 24 weeks: the whipsaw finish |

Hidden total: 2024-07-08 → 2026-12-28 = 2.48 years. A 7-day maturity gap (the label horizon)
separates visible→holdout and holdout→catchup, so no feature computed at the cut can peek.
The famous collapsed coins (LUNA/LUNC, FTT, and the rest of the delisting-carrying universe)
live INSIDE the visible window this time — teams must design through them, not be surprised by
them. Data is the same shared sealed parents (futures `aecb2a5a…`, spot `914743c3…`): zero new
market bytes.

## 3. The visible score (law P3-V73): certainty-adjusted seasons

The graded window is cut into five 36-week blocks (2021-01-18, 2021-09-27, 2022-06-06,
2023-02-13, 2023-10-23; the first candidate start 2021-01-04 was rejected: its first two weeks
carry only 39 of 40 coins). For a book: unique Sharpe per block
(returns beyond the equal-weight basket, by regression — the V65 `beyond_market`), then

    score = mean(blocks) − std(blocks)

plus two structural gates, reported every round:

- no catastrophic season: worst block > −1.0;
- stress floor: mean block unique Sharpe ≥ 0 when the whole replay runs again at DOUBLE the
  graded costs (graded is already 2× taker; stress is 4×). Thin, overfit alpha dies under
  friction; real edge survives it.

Why mean−std and not the era-minimum (V71) or the plain average (V68): the minimum hands the
score to a single season and rewards books that are flat everywhere (five of six V71
era-positive books flipped negative on the seal); the plain average rewards one lucky season.
Mean−std rewards a book that earns in most seasons and never relies on one — a fold-stability
statistic in the spirit of CPCV, computed on a frozen block structure the teams can see.
The shadow score (crash/rally/flat kind-minimum) is still recorded for the edition's own A/B
of scoring rules, never shown, never ranked.

Feedback per round is own-lane only: the block table, the stress table, the gates, the usual
limits and quarterly detail. No ranks, no other team's numbers, nothing from the sealed years.

## 4. The verdict (sealed, one shot, V68-lineage law P1)

Every team's final-round book is replayed on the holdout at doubled costs:

- joins: holdout Sharpe > 0 AND unique Sharpe > 0 AND beats the always-short control AND all
  safety limits (drawdown, turnover, net exposure, beta, breadth — the frozen `safety` block).
- diversity cap: greedy by unique Sharpe, pairwise correlation of unique returns ≤ 0.6.
- three frozen weight sets (unique-over-volatility, inverse-volatility, equal) are combined;
  PROVEN requires EVERY weight set to pass:
  - t > the line of luck (10 000 block-permutation tournaments, seed 73, 28-day blocks,
    cross-checked against a K=40 random-book bench through the full sealed path),
  - no condition block (crash/flat/rally of the basket) loses more than the frozen maximum,
  - drawdown at 10% target volatility under the frozen maximum,
  - catchup Sharpe > 0.
- prequential anchor: weights fitted on the holdout's first half only, scored on the second
  (split 2025-07-07); published beside the descriptive full-window number, never instead.

The verdict is rendered in days, from history inside the tape — Roberto's law. Paper only
after a verdict, and only under paper authority (no real orders, no live capital).

## 5. Field mechanics

12 blind teams × 3 rounds × 90 minutes, the proven jail/gateway/kit machinery (V71 lineage,
stage renamed `.desk-lab3`, neutral names, no edition leakage). Books are constrained by the
kit's lint: max 5 free parameters per book (structural anti-overfitting), overlap cap 0.5
against earlier-chosen ideas, risk limits as in `safety`. Controls: always-long and
always-short graded on the same blocks; random-book bench for the luck line.

## 6. Adversarial notes (pre-registered, before any result)

- Mean−std has NO evidence of predicting the seal better than era-min or average did; rho may
  come back near zero or negative again. The edition measures this honestly: rho(visible
  score, sealed holdout) is published with the verdict whatever its sign.
- Forward chronology has one proven instance (V68) and the seal it proved is spent. V73's
  seal is a different 2.5 years — a pass here is new evidence, not a rerun.
- Five 36-week blocks on 180 weeks is a small sample for a std; the score is noisy by
  construction. That is accepted: it steers teams, it never decides the verdict.
- The visible window ends at the March-2024 top; the seal starts at the blow-off's shoulder.
  A book tuned to the ETF run-up could look great and die at the seam — which is exactly the
  generalization failure the edition exists to catch.
- Stress replays double organizer grading cost per round; if the field's grading becomes the
  bottleneck, stress is computed on futures only (already the plan) and never skipped.

## 7. Lineage

Forked from the V71 worktree head (infrastructure only): V65 exam engine, V66 combine/diversity,
V9 store/repository, jail/gateway/kit machinery. V71's inverted calendar, era-minimum score and
all V71/V68 results are NOT reused; the V71 paper desk stays in its own worktree. The shared
market-data parents are reused by reference (standing directive: never duplicate).
