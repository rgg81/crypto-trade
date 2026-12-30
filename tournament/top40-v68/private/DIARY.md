# V68 diary

2026-12-28 (midday). Plan approved. Steps 2-3 executed and frozen at 12:18Z.
Step 4: stage built at ~/.desk-lab after finding that ~/.book-lab is V67's live stage and
prepare() would have clobbered its kit mid-field. Mounts sealed-clean (spot to 2020-06-22,
futures to 2024-06-23 weeks; no manifests). Kit text audit clean (no seal dates, no ids, only
the neutral "hidden period" phrasing). Two-team trial started 12:4xZ: 900 s, one round,
references grading first (~6 books, both markets). Console: private/trial-console.log.
Trial green at 13:53Z: preflight PASS, two distinct real ideas, two valid books, zero errors,
4/5 parameters, era test visible in both NOTES.md, gate refused nothing. Step 4 complete.

## 2026-12-30 — paper desk promoted (Roberto)

Combined book -> paper: tools/v68_paper.py (prepare/cycle/status), five frozen books at
verdict shares, seam 2026-12-28T00:00Z, parity-or-refuse every cycle, cron watchdog
13:00 UTC daily. First clean cycle PASS 5/5; forward 3 days: -0.14%, DD 0.26%.
The standing up exposed real data-law findings — PAPER.md sections 1 and 4 of "data
discipline" (metadata drift; retroactive terminations dropped by the desk freeze; sealed
parent aecb2a5a untouched throughout). Extend tool gained an OFF-BY-DEFAULT
--frozen-past-weeks flag; strict refusal remains law for everyone else.

## 2026-12-30 — adversarial review of the V69 plan (Roberto law: review everything)

Independent reviewer + own re-verification from cached sealed curves overturned parts of
LESSONS-V69 v1: shares are uniq-Sharpe/vol (frozen code, not accidental risk parity); the luck
line is already a correlation-aware bootstrap (reproduced to 4 dp; seed noise +-0.04); the
margin is WEIGHT-RULE-dependent (t 1.95 tilted / 1.63 1-vol / 1.46 equal vs line 2.09); honest
forward anchor is prequential +0.43; the min-half stability rule was anti-predictive (t08 worst
catchup SR -0.16) and is killed; visible-metric "signals" were noise-level at n=12; canary lane
replaced by a K=40 random-control bench. Verdict itself unchanged (rule was frozen); its
DESCRIPTION now honest. v2 shipped with full changelog (Appendix E). New laws: do not spend a
seal twice; seals age; program trial register.
