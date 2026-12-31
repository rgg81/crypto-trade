# V71 organizer diary

2026-12-30 — Edition opened. Forked from V68 line (branch base 9a10c996) because V70 runs on
another agent. Source of rules: `tournament/top40-v68/LESSONS-V69.md` v2 (adversarially revised).

2026-12-30 — Inverted geometry adopted (L13 seal-aging): visible = spot 2018-04..2020-06 and
futures 2024-07..2026-12 (five 26-week eras); SEALED holdout = 2021-01-18..2023-01-16 (104 wks),
catchup = 2023-01-23..2023-07-17 (25 wks) — the blow-up era (LUNA, FTT, the cascade) never honestly
sealed because every earlier seal used the survivor-only universe. Same sealed tape bytes as V68
(generation ids unchanged). History floor 2023-10-02 enforced three ways: design law, replay clamp,
mount trim. Blur is 11 weeks past the true catchup end so the mount edge does not mark the seam.

2026-12-30 — Kit: five futures eras named (melt-up/December dump, blow-off top/spring flush,
summer rally/autumn cascade, the 2026 bleed, the whipsaw finish). Score = lowest era Sharpe.
V68 kind-minimum kept as shadow. Averages computed: spot basket -75%, futures basket -77% over the
visible years (4 crash / 4 flat / 2 rally quarters).

2026-12-30 — Rules frozen (FROZEN.json, design sha ea002cb2...). Checks green before freeze:
lint PASS + selftest; spot+future calendars verified against the shared store by the engine's
accessors (52 weeks, 40..40 coins/week both sealed windows; first full week 2018-04-16 matches).

Next: blindness audit of staged mounts; v71 test suite; two-team trial; field; preflight + bench
before any seal is spent.

2026-12-30 — TRIAL GREEN (trial-console.log, trial-team-0X-r1/): gateway preflight pass; 14
references graded on the inverted tape; team-01 ("Ticket size") and team-02 ("Absorption
asymmetry") both valid, no failed limits, full round+grade ~15 min each. result.json carries the
five by_era entries + shadow_score; feedback.md shows the era table with own/long/short controls,
zero sealed-window tokens (blindness grep clean). Note: on this visible tape the always-short
era-minimum (-2.16) is worse than always-long (-1.94) — the era rule bites, which is its purpose.
Field (12x3x90 min) awaits Roberto's go per the round-by-round approval law.

2026-12-30 17:15Z — FIELD INTERRUPT (attempt 1) + ROOT CAUSE. team-09's draft failed 3x with
"Gateway starting: deadline"/"no local fallback"; runner aborted the field by design (no idea ->
no rounds). Isolation: a SECOND default-profile gateway (pid 3379241, started 17:01:35Z) had been
auto-spawned by the concurrent V70 field's jailed team-08 CLI; it never bound gateway.sock (owner
279349 since Dec 15) but held its fds, poisoning other CLIs' gateway discovery. Killed the
duplicate (SIGTERM->SIGKILL, no in-flight work; it owned no socket), verified single gateway,
restarted field: preflight PASS 17:18:28Z, team-09 drafted 17:22. Residual hazard while both
fields run on one profile: a repeat spawn could hit mid-round agent calls; the round repair path
retries there, and the bench (CPU-only) is unaffected. Draft phase is the only fatal window.

2026-12-30 18:0xZ — P4 BENCH DONE (private/bench.json, K=40 random control books through the full
sealed path, report-only): catchup Sharpe mean -0.82 sd 1.38, MAX +1.61, p95 +1.17; holdout unique
mean +0.02 (unbiased sanity ok) sd 0.39 max +0.74; both-positive 20%. Read: pure luck reaches
Sharpe ~1.6 on a 25-week catchup and 1 in 5 random books looks positive on both seals. This is the
scale that kills any temptation to select or validate members on catchup alone; the t-vs-line gate
on the 104-week holdout (P1, every weight set) remains the authority, catchup is confirmation.

2026-12-31 03:40Z — FIELD INTERRUPT #2 (r2 tail). ten of twelve r2 books graded valid; team-01 and
team-07 stopped early -> runner exits 1 by design ("run this again"). Cause is the same host-level
loop as attempt 1: jailed agent CLIs (four were traced, all spawned from the CONCURRENT other-
edition field under ~/.signal-lab) each auto-spawned a zombie default-profile gateway on a
connection blip; zombies never bind gateway.sock but poison other CLIs' discovery. Real gateway
279349 stayed healthy throughout (fresh heartbeat, backlog 0). Killed the four zombies, single
gateway verified, resumed field 03:41Z to finish r2 for 01/07 and run r3. If the loop keeps
recurring mid-round, the structural fix (one gateway per edition / disable in-jail autostart) is
known — it is an infra change and would rebind the stage, so it stays a last resort mid-edition.

2026-12-31 08:38Z — FIELD CLOSED (exit 0), 36/36 valid rounds. Six books positive on the era-
minimum at doubled costs: 06 +0.94, 09 +0.86, 03 +0.51, 12 +0.47, 08 +0.25, 05 +0.03. Round-model
resume worked exactly as designed (two zombie-gateway interrupts absorbed without losing a round).
Verdict next: preflight, then the single spend of the blow-up-era seals.

2026-12-31 — VERDICT SPENT (private/verdict/). NOT PROVEN under frozen P1. Per-team holdout: only
team-10 (SR 0.86, unique 0.86) and team-12 (SR 0.43, unique 0.71) clear gates; of the six visible
era-positive books, FIVE go negative on the blow-up-era seal (03, 05, 06, 09 negative; 08 positive
SR but fails the always-short control); four others fail only always-short (positive but a
directionive bet). Combined = [10, 12]. Every weight set: holdout SR ~0.77-0.80 (+8.0..8.7% over
2y), catchup SR 1.32-1.49 (+3.1..3.5%), DD ~11.5-11.8%, all three conditions positive — but t
1.40/1.42/1.40 vs luck line 1.91 -> all three fail ONLY on luck. Prequential anchor 0.24/0.65/0.52.
Baseline unique (EW basket) 0.47. Verdict per set: positive, not proven. Seals spent; no refit
against them. The inversion did its job: it re-broke visible->sealed (r3 era-min vs sealed SR
correlation again near zero, n=12) and showed the era rule cannot manufacture robustness — the
survivor is the book that was never visible-positive.

## 2026-12-31 12:05Z — team-12 owner-pick paper desk LIVE (post-verdict, non-qualifying)

Roberto directed promoting team-12 alone despite the NOT PROVEN verdict. Promotion recorded as
`organizer_discretion_non_qualifying`; forward paper is an independent test of a pre-registered
expectation (PAPER.md), never ladder evidence, never a re-verdict against the spent seals.

Implemented `tools/v71_paper.py` (V68 desk laws on V71's own exam/verdict path): single book
(entered r3 bytes via the verdict's own resolution), seam = visible end 2026-12-28T00:00Z,
desk-scoped hardlink store (sealed parent untouched, past-frozen lifecycle law), costs = the
frozen engine's. Parity two ways: anchor replay equals the graded r3 score exactly (tol 1e-6),
and every cycle's equity equals the anchor hour-for-hour up to the seam (drift ≤ 1e-9 — cycle 1
exact). Cycle 1 at 10:36Z: complete, refused=[], forward 3 days +0.27%, max DD 0.41%.
Daily cron `v71-paper-desk-daily` (13:05 local, script-only watchdog) created.
