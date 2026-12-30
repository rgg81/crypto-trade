# Top 40 V68 — paper desk (post-verdict, no real orders)

Authority: Roberto, 2026-12-30 — "perfect, let's promote this combined book for paper
trading." This follows the sealed verdict of 2026-12-29 (PROVEN; `private/verdict.json`,
t = 2.20 vs luck line 2.09, catchup Sharpe 1.51). Paper authority permits **no real
orders and no live capital**. Historical (sealed) and forward (paper) evidence are kept
separate in every artefact.

## What runs

The combined book exactly as the verdict sealed it: five frozen member books, each in its
own account, at the verdict's frozen risk shares. Sources are byte-locked (`desk.json`
holds sha256 of every `strategy.py`; a moved byte refuses the desk).

| member | book | share |
|---|---|---|
| team-06 | Units Delivered to Raise Money | 44.6% |
| team-08 | Forced Flow at Broken Levels | 29.0% |
| team-03 | The Loud Hour | 17.6% |
| team-04 | The Ejection Queue | 4.6% |
| team-02 | Marked, Not Bought | 4.1% |

- Seam: 2026-12-28T00:00:00Z (frozen at the catchup end; never moves).
- Replays run on the V68 design's own cost view (fee 5 bps, 3 h delay, delisting 25 bps,
  cost multiplier 2.0), same engine path that rendered the verdict.
- Driver: `tools/v68_paper.py` (prepare / cycle / status). Cadence: daily 13:00 UTC cron
  job `v68-paper-desk-daily` (script-only watchdog; silent unless something is wrong —
  Monday one-line forward status; alert on any refusal).

## Parity law (every cycle)

Each cycle re-replays every frozen book from the catchup start and must reproduce the
sealed catchup equity hour-for-hour up to the seam (tolerance 1e-9), or the cycle is
recorded `refused` and forward numbers are withheld. First cycle result below.

## Data discipline found while standing this up

1. The append of live bars past the seam initially REFUSED: over the weekend Binance
   metadata aged (183 contracts ended upstream), and a full historical rebuild no longer
   reproduced the sealed parent's stored weeks (differences appear in the past, e.g.
   EOSUSDT weeks in 2020-06). That refusal is correct law — the past may not be
   reinterpreted. Resolution: `tools/extend_generation.py` gained an opt-in
   `--frozen-past-weeks` flag — the parent's stored weeks stay authoritative before the
   seam; rebuilt membership applies strictly to forward weeks. Default behaviour for all
   other editions is unchanged (strict refusal).
2. The desk store lives under `state/top40v68/paper/store/` as a hardlink copy of the
   sealed futures generation, extended in place; the shared generations root and the
   sealed generation `aecb2a5a…` receive no paper writes and stay byte-exact.
3. Desk layout follows the broker's submission rule: each desk holds `book/strategy.py`
   alone; anchors and configuration live beside it, never inside the book folder.
4. The first cycles REFUSED on seam parity for team-03 (drift 5.3e-4) and team-06 (8.3e-4)
   — not noise: the append refreshed the lifecycle table with 182 terminations the sealed
   generation never carried (a weekend batch upstream), and 40 of them date `last_real_bar`
   BEFORE the seam — retroactive reinterpretations of the exact window the verdict rendered.
   Bars, funding, exits, notices and membership before the seam are byte-identical; only
   the lifecycle aged. Law applied: the desk store freezes the parent's lifecycle for the
   past — `tools/v68_paper.py:freeze_past_lifecycle` keeps parent rows plus genuinely
   forward terminations (`last_real_bar >= seam`) and drops retroactive ones, writing a
   hardlinked `-frozen` sibling (the tool's own seal refuses in-place edits; the sealed
   original stays untouched, `expected_id` anchors the copy's manifest).

## Forward record

- 2026-12-30 01:22Z cycle opened (class `paper`, 5/5 parity, seam drift < 1e-9 on every
  member; store `4e8686e9…`). Forward of the seam (Dec 28-30, 3 days):
  combined -0.14%, max DD 0.26%.

| member | share | equity at seam | now | forward |
|---|---|---|---|---|
| team-06 | 44.6% | 1.0361 | 1.0346 | -0.14% |
| team-08 | 29.0% | 0.9984 | 0.9984 |  0.00% |
| team-03 | 17.6% | 1.0177 | 1.0151 | -0.26% |
| team-04 | 4.6% | 1.0354 | 1.0285 | -0.66% |
| team-02 | 4.1% | 1.0514 | 1.0522 | +0.08% |

- Daily cycles: cron job `v68-paper-desk-daily` (13:00 UTC, script-only, silent unless
  refusing; Monday summary line). History: `state/top40v68/paper/cycles.jsonl`.

## Expectation revision (2026-12-30, after adversarial review of LESSONS-V69 v1)

The desk's forward numbers are judged against the **prequential anchor**, not the
descriptive verdict Sharpe: weights-fit-on-half-1 evaluated on half-2 of the holdout
gives Sharpe ≈ +0.43 for the combined rule (full-window descriptive: 1.38; combined-window
verdict t: 2.197 vs empirical line 2.091; under naive 1/vol or equal weights the same
t falls to ~1.6/~1.5, below the line — the margin is rule-dependent). The verdict stands
as rendered — the rule was frozen before the seal — but decay monitoring, any promotion
language, and retirement triggers use ~0.4-0.5 as the expected forward Sharpe at the
book's own volatility. Basket-relative drawdowns are the regime-safe trigger. Details:
`LESSONS-V69.md` §§0-2, Appendix E.
