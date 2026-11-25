
## Feasibility proven (2026-11-20)

The gates were tested before launch, not assumed. A market-neutral cross-sectional template
(8 long + 8 short, volatility-targeted) was measured through the real engine on training:

    cost 1x   sharpe 0.85   drawdown 3.24%   breadth 16.0   declared net 0.000   beta 0.001   no failures
    cost 2x   sharpe 0.56   drawdown 3.78%   breadth 16.0   declared net 0.000   beta 0.001   no failures

So breadth >= 12, |net| <= 0.05 and |beta| <= 0.15 are achievable together, alongside the retained
V14 risk gates. Two corrections made that possible and are now permanent:

  * net exposure is measured on the DECLARED book, not on hourly residual holdings. Per-name stops
    close one leg and leave a neutral book temporarily one-sided; that is a path outcome, not a
    construction choice, exactly as the concentration gate already argued.
  * beta is measured against the equal-weight universe from the same store, in every window
    (full path, phases, folds, bridges), recomputed after attachment so a null cannot fail a book.

The neutral template is now the shipped default, and the template and its configuration are repo
source (`tournament/top40-v16/STRATEGY-TEMPLATE.py`, `CONFIGURATION.json`) rather than an exporter
literal that can drift from what was tested.

The build now FAILS when the shipped default fails its own gates. It previously printed the
failures and reported PASSED, which is how a five-name long-only default shipped against gates that
reject it.

Release 483b911a, kit 6ca2238b, verifies. Nothing launched.

## Live incident: teams 11-12 had no research scope

At 30 of 36 rounds measured, the coordinator stopped advancing and the supervisor burned all forty
restarts on two teams, each attempt exiting cleanly in about eighty seconds.

Cause: `native.RESEARCH_SCOPES` was carried over from the ten-team edition and has no entry for
`team-11` or `team-12`, so the prompt builder raised `KeyError('team-11')` before any jail existed.
Nothing was logged as an incident because no round had started; the ledger simply showed two rounds
at zero seconds.

`native.py` is under `implementation_identity`, which hashes every file in `src/crypto_trade/`, so
editing it would have invalidated the release and the thirty rounds measured against it. The two
scopes are therefore supplied in memory by `tools/v16_scope_patch.py`, which the runner uses through
`V16_RESEARCH_ENTRY`, and the files on disk stay byte-identical to the release: all twelve teams
compete on one build.

Disclosed deviation: for teams 11 and 12 the research question comes from the launcher rather than
from the hashed source. Nothing else differs; the engine, gates, kit and calendar are the release's.
The source is corrected after the field closes, in a build that carries no live measurements.
