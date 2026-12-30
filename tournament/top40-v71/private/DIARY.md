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
