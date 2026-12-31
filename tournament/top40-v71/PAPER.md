# V71 paper desk: team-12, owner pick

## Authority and class

Paper authority only: **no real orders, no live capital**. Evidence class
`paper_owner_pick_non_qualifying`: this desk is NOT ladder evidence and does not revise the
V71 verdict. The verdict stands as recorded: **NOT PROVEN** (every combined weight set was
positive but t 1.40-1.42 < luck line 1.91; see `private/verdict/verdict.json`).

Promotion basis, recorded verbatim in `state/top40v71/paper/desk.json`:
`organizer_discretion_non_qualifying` — on 2026-12-31 Roberto directed promoting **team-12
alone** to paper. Selection reason (decided before any forward bar, from sealed evidence
already spent once): team-12 was the edition's only book positive in all five visible eras
(r3 era-min +0.47; melt-up +2.0, blow-off +1.0, summer +0.6, bleed +1.3, whipsaw +0.5),
passed both seal gates (`JOINS`: holdout SR +0.43 / unique +0.71 / +4.1% / DD 6.7%; catchup
SR +2.04 / unique +2.29 / +6.1% / DD 2.0%), and did not flip sign across weight sets.

## Geometry

- Book: team-12 round 3, exact entered bytes (resolved by `tools/v71_verdict.py entered()`),
  share 1.0, sized as the team sized it. Source hash pinned in `desk.json`.
- Seam: **2026-12-28T00:00:00Z** — the visible-tape end. Everything ≤ seam is graded
  historical evidence; everything > seam is forward paper. Never mixed in either direction.
- Store: the sealed futures generation `aecb2a5a…` enters as a hardlink copy under
  `state/top40v71/paper/store/`; addenda extend that copy only (additive, past-frozen
  lifecycle: terminations the parent did not carry with `last_real_bar` before the seam are
  dropped). The shared generations root never receives paper writes.
- Costs: the frozen engine's own (doubled taker + funding), identical to the graded replay.

## Parity or refuse (passed at cycle 1, re-proved every cycle)

1. Anchor: replaying the pinned book on the graded store reproduces the field's r3 result —
   era-min score and per-era scores equal `state/top40v71/field/team-12/r3/result.json`
   (tolerance 1e-6); anchor equity stored hourly (`desks/team-12/anchor.parquet`).
2. Each cycle replays on the extended desk store; equity must match the anchor hour-for-hour
   up to the seam (drift ≤ 1e-9 — cycle 1: exact) and the recomputed era-min must still equal
   the graded score. Any breach ⇒ `refused`, forward numbers withheld, cron alerts.

## Published forward expectation (pre-registered, 2026-12-31)

From spent seals only, stated before any forward bar counted:
- prequential holdout: fit half (2021-01..2022-01, LUNA melt) SR **-0.16** — blind half
  (2022-01..2023-01, FTX collapse) SR **+1.07** (+5.0%) — i.e. the book is at its best
  *after* the regime it looks like it was built for, not during it;
- catchup (2023-01..07) SR **+1.97**, +6.1%, DD 2.0%;
- working bar: **SR ≳ 1.0 (≈ +2%/quarter at this size), drawdown < 10%**, and not
  systematically negative versus the 40-coin basket. Decay below the bar for 8+ weeks is
  reported as decay, not excused.

## Cadence and retirement

- Daily cycle: cron `v71-paper-desk-daily` (script `~/.hermes/scripts/v71_paper_daily.sh`,
  silent unless alert; Monday one-liner with forward return/DD vs the bar).
- Weekly: basket-relative check appended to the diary log.
- Retire when: parity refuses twice consecutively, or 12 weeks forward with SR < 0 vs the
  basket (the edition's own lesson: visible and sealed disagreed, rho -0.23; the desk exists
  precisely to see which one the future agrees with).
- The desk can never be re-qualified against the spent V71 seals; a successor edition gets a
  fresh design and fresh seals.

## Cycle record

| cycle | at (UTC) | generation | parity | forward days | forward return | fwd max DD |
|---|---|---|---|---|---|---|
| 1 | 2026-12-31 10:36 | e354d9c7… (frozen-past of bf396221…) | exact | 3 | +0.27% | 0.41% |

Seam equity 1.1189 (the book made +11.9% across the visible 2.5 years before the desk began).
