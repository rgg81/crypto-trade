# V62 FINAL master ranking — all periods (revealed 2026-12-22)

IS = development ladder best round (1x). HOLDOUT = sealed 2025-07-21 -> 2026-07-20 (12m).
CATCHUP = sealed 2026-07-27 -> 2026-11-24 (4m). All full frozen ladder, exclusive ends, UTC.
Full-field reveal is DIAGNOSTIC (organizer-only, best IS round per team); formal classification
stands: IS passes = team-03 r3, team-09 r3; holdout passes = 0/2; no paper-qualified book.

| # | team | family | best IS | IS pass | rd | holdout Sh | beta | rd | catchup Sh | beta | mechanism | decay | unseen sum |
|---|------|--------|---------|---------|----|-----------|------|----|-----------|------|-----------|-------|-----------|
| 1 | team-05 | convex_vol_breakout | +0.77 | fail | 2 | +1.35 | -0.077 | 2 | +1.85 | +0.042 | passed | 0.00 | +3.20 |
| 2 | team-02 | neutral_relative_value | +1.70 | fail | 3 | +1.19 | -0.052 | 3 | +1.33 | +0.001 | failed | 0.00 | +2.52 |
| 3 | team-11 | trend | +0.91 | fail | 3 | -0.42 | -0.064 | 3 | +1.86 | -0.019 | passed | 0.60 | +1.44 |
| 4 | team-10 | convex_vol_breakout | +1.07 | fail | 2 | -0.92 | -0.008 | 2 | +1.42 | +0.041 | failed | 0.11 | +0.50 |
| 5 | team-12 | neutral_relative_value | +0.94 | fail | 1 | +0.37 | +0.003 | 1 | +0.03 | -0.060 | failed | 0.38 | +0.40 |
| 6 | team-09 | regime_gated_mean_reversion | +1.32 | **PASS** | 3 | +0.14 | -0.065 | 3 | -1.06 | -0.058 | failed | 0.57 | -0.93 |
| 7 | team-03 | carry | +1.16 | **PASS** | 3 | -1.03 | -0.019 | 3 | -0.41 | +0.099 | failed | 1.91 | -1.44 |
| 8 | team-06 | trend | +1.27 | fail | 2 | -1.70 | +0.025 | 2 | +0.15 | +0.055 | passed | 2.95 | -1.54 |
| 9 | team-08 | carry | +1.16 | fail | 1 | -1.67 | +0.007 | 1 | -0.08 | +0.031 | failed | 3.20 | -1.75 |
| 10 | team-01 | trend | +0.41 | fail | 3 | -0.83 | -0.007 | 3 | -1.07 | -0.001 | failed | 0.49 | -1.90 |
| 11 | team-04 | regime_gated_mean_reversion | +1.39 | fail | 2 | -1.52 | +0.002 | 2 | -3.32 | +0.031 | failed | 0.88 | -4.84 |
| 12 | team-07 | neutral_relative_value | +1.13 | fail | 1 | -3.27 | -0.006 | 1 |   — timeout* | +0.000 | failed | 4.26 |   —  |

* team-07 catchup measurement exceeded the 120 s measure CPU limit (r1 book); result is a
resource artifact, not a market verdict. Its holdout (-3.27) stands.

Headline: the two sealed windows agree with each other and disagree with development.
team-05 (vol-breakout, IS 0.77) and team-02 (neutral-RV, IS 1.70) are the only books positive
on BOTH unseen periods (+1.35/+1.85, +1.19/+1.33); team-05 passed mechanism consistency with
zero decay. The formal qualifiers collapsed (team-03 -1.03/-0.41) or faded (team-09 +0.14/-1.06).
IS stars inverted (team-04 +1.39 -> -1.52/-3.32). Development rank carried ~zero information
about the sealed year — the V62 dataset is the strongest evidence yet that the ladder must
reward regime-shift robustness, and that two independent unseen windows are needed per edition.

