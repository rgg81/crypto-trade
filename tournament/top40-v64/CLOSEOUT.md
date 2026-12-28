# V64 CLOSEOUT — 2026-12-28, organizer directive

**Status: CLOSED by Roberto ("Shut this edition as the worst ever"). No sealed verdict was
rendered and none can be: V64's design wall (2026-12-21) gave every team the entire existing
tape, so the only genuinely unseen spans were calendar-future (2027-2029). That forward-gate
design is hereby rejected tournament law. All evidence in this file is IS-class only.**

## What this edition is

V64 was forked after the 2026-12-25 survivorship-flaw discovery (shared generation 3766c1c6 =
80 survivor-only coins; all V14-V63 holdout evidence void). It re-ran the law on the corrected
generation a51f2dae (805 coins incl. LUNA/FTT/USTC collapses) and became the first edition to
complete a full blind field on corrected data: 12 teams, all `auto`, 3 research rounds each,
36/36 rounds graded, zero engine/data failures, zero leakage incidents (OS-jailed lanes, audited
kit e10ab659, release 63930aa2, check-edition GREEN, cert f5 LAW CERTIFIED on witnesses).

## Law work that survives this edition (committed)

- R4 path-relative rally participation (87cf53ba)
- R5-B sleeve-relative fold/underwater/crisis semantics (c242e04e)
- R6 execution_liquidity episode-scoped damage, ceilings frozen (0f0eb1a4)
- 3-round budget law; witness tilts; 191-test V64 suite; exposures register v1
- Stress-cache prune tool; stage-recovery references

## Full field record (all 36 rounds; IS-class evidence)

team | r1 | r2 | r3 (best) | outcome
--||--||--|--|--
team-01 trend            | -0.07 wf:F | +0.09 wf:F | +0.95 wf:F | failed (best dev Sharpe, walk-forward breaks)
team-02 neutral_rel_value| +0.07 wf:T | +0.42 wf:T | +0.63 wf:T | failed on gate card
team-03 carry            | +0.24 wf:F | -0.40 wf:T | -0.11 wf:F | failed
team-04 regime_gated_MR  | +0.39 wf:F | +0.40 wf:F | **+0.87 wf:T PASS** | **IS-qualified (1/12)**
team-05 convex_vol_BK    | +0.67 wf:F | +1.01 wf:T | +0.66 wf:F | failed — r2 near-clean, r3 regressed (overfit-back trace)
team-06 trend            | +0.11 wf:F | -0.47 wf:F | -0.08 wf:F | failed
team-07 neutral_rel_value| +0.76 wf:T | +0.71 wf:T | +0.30 wf:T | failed on gate card
team-08 carry            | +0.17 wf:T | +0.47 wf:F | -0.10 wf:F | failed
team-09 regime_gated_MR  | +0.14 wf:T | +0.07 wf:F | +0.09 wf:F | failed
team-10 convex_vol_BK    | +0.35 wf:F | -0.43 wf:F | +0.04 wf:F | failed
team-11 trend            | -0.17 wf:F | +0.20 wf:F | +0.70 wf:F | failed
team-12 neutral_rel_value| (no submission, 3 attempts) | +0.17 wf:T | +0.02 wf:T | failed

Crisis-stress survival was 10/10-fold with 0 hard failures for nearly all books; rejections were
generalization walls (walk-forward, sign test, rally capture, gate cards) — the discrimination the
law exists to make. Deep-dive best-round diagnostics (deflation, rank-IC, ablation) land in
`deep-dive/` as the uniform IS-class record.

## Promotion authority

**None.** team-04's pass is IS-only; under the classification law (IS -> sealed holdout ->
catchup -> paper) it has not passed any unseen-data gate and is NOT paper-eligible. The V62 t-05
and V63 t-02 paper desks remain diagnostic-only (defective tape). No real orders or capital, ever,
from this edition.

## Next-edition law (Roberto, 2026-12-28 — verbatim intent)

1. Generalization is tested on **data we already have**: a SEALED 2-YEAR holdout inside the
   existing corrected tape. Teams are blind to it: the training/IS wall is cut at least
   2 years + buffer before the tape end, and no lane mount ever contains sealed bars.
2. The verdict must be renderable within **weeks of the field closing** — no
   calendar-future gates. Organizer burns of the sealed span (certificates, sweeps) do not
   unseat team-blindness as long as no sealed outcome or window-derived signal reaches a team
   before reveal; disclosure via the exposures register is mandatory.
3. After the sealed verdict: **6 months paper trading** for winners, then close.
4. Each edition improves idea/code/tests from the previous, but teams are always NEW and blind:
   no knowledge of past editions or strategies leaks to lanes.

**Full failure ledger and the next edition's design law: see `NEXT-EDITION.md` (same directory).
Machine tripwire: `tools/simple/lint_edition_design.py` — running it against this edition's own
frozen design.json reproduces exactly why it was shut.**

## What failed here, honestly

- The forward-only amendment (b2d372ac) mis-solved the burned-history problem: it made every
  gate unrenderable inside the edition clock. A tournament with a 2-year verdict horizon is a
  research program, not a tournament.
- 7 days elapsed between edition opening (data-flaw discovery) and field launch; the field
  itself took 17.7h and needed no rework. Pre-flight (corrected tape, four law repairs, 5
  certificates, 8 sweeps) was the cost of the inherited data defect — recorded so the next
  edition starts from a healthy tape and spends that time on teams instead.
