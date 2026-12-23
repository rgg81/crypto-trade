# V62 paper desk — team-05 r2 (NON-QUALIFYING, by organizer discretion)

Date: 2026-12-22 (decision: "let's promote team-05 only" — Roberto)
Classification: **non-qualifying research observation desk. Paper authority. No real orders, no
capital. Forward tape never counts as ladder evidence and never retroactively qualifies anything.**

Why team-05 is NOT a ladder graduate: team-05 r2 (`convex_vol_breakout`) **failed the V62 IS field**
(cost/activity discipline — the same `all_fold_risk_activity_costs` wall that took 13 of 36 rounds).
Formally V62 qualified 2 books and both failed the sealed holdout (0/2), so **zero books earned paper
promotion by the ladder**. This desk exists because the organizer elected, with full knowledge of that
classification, to observe forward the single book that the full-field sealed reveal (organizer-only
diagnostic, commit `3771e119`) identified as the strongest unseen-evidence object in the era:

```
holdout   Sharpe +1.35   beta -0.077   mechanism consistency: PASSED
catchup   Sharpe +1.85   beta +0.042   forward decay: 0.00 (edge did not shrink — it held)
combined unseen: +3.20  — best in the field, only book positive in BOTH sealed windows
configuration: breakout_days 20, squeeze_days 14, vol_target 0.22, net_lean 0.42, max_gross 0.9
              (5 parameters — exactly at cap B1)
```

The selection-bias caveat is recorded deliberately: choosing the reveal winner means the forward edge
should be expected BELOW the revealed combined +3.20. The desk is the falsification test on truly
unselected future data, not a coronation.

## Desk identity

| item | value |
| --- | --- |
| desk | team-05, round 2, family `convex_vol_breakout` |
| bundle | `c9267ae31a3c304db3363230e14f4c269a7e9c8e5861b8297d40d7edca5d89e4` |
| frozen source/config | `paper-view/catchup/team-05/report/bundles/<id>/` (strategy.py + sidecar) |
| seam | 2026-11-24T00:00:00Z (V62 catchup close) |
| replay origin | 2022-07-11 (V62 fold-1 series start) |
| evidence class | `retrospective_screening` — the forward store is organizer-side continuation; the frozen bundle bytes are the measured ones |
| market store | sealed shared generation `3766c1c651119b7e…` (append-only by reference; `live/` is the forward-only evidence class, never a re-measurement input) |
| CPU identity | **CPU 15** — the V62 engine's own `require_runtime()` guard (unlike V56/V58 desks on their editions' cores); all V62 receipts stay on CPU15 |
| root | `state/top40v62/paper/` (desk), `state/top40v62/paper-view/` (release copy: sealed release + reveal catchup by content, 1.1 GB, disposable) |
| runner | `tools/paper_v62.py` (fork of `paper_v58.py`, evidence store hardened: O_NOFOLLOW → no symlinks in the view) |
| cadence | hourly cycle `:43` UTC (fleet-unique minute; Mon 02:00 skipped to free the 8h-boundary bar), cycle-1 ≈ 700 h replay then ~1 h advance |
| parity rule | cycle-1 decision steps must reproduce the frozen catchup seam checkpoints; `parity=PASS` else the desk is torn down — a fork means an identity bug, not a market result |

## Authority

Paper only. No `launch.json`, no orders, no capital. This desk adds no qualification to any book and
changes no V62 ladder classification: 2 IS passes, 0 holdout passes, **0 ladder-qualified desks**;
team-05's desk is a *research observation*, labelled so in every receipt.
