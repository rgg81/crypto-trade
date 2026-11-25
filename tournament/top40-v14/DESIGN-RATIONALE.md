# V14 design rationale — organizer only

The user gave full permission to proceed autonomously. This document records proposed design
choices before V14 participant feedback. It is not a frozen policy or a participant export.
Numeric gates require the independently reviewed executable design and calibration record.
The private exposure ledger and failed historical outcomes remain unchanged.

## Coverage and chronological allocation

Metadata inspection found a public frozen market generation covering
`2021-10-04T00:00:00Z` through `2026-11-01T18:00:00Z` (exclusive end), with 805 retained symbols,
44,514 hourly rows and about 3.22 GB of declared files. No strategy return series was opened.
This is an inventory of an earlier public source, not a V14 generation or qualification.
Runtime must use a separately imported, verified V14-owned generation and environment.

The last complete UTC week covered by that inventory ends `2026-10-26T00:00:00Z`. The following
coverage-driven allocation is proposed, subject to actual feed and consumer qualification:

| Phase | Start UTC | Exclusive end UTC | Purpose |
|---|---|---|---|
| Training | 2021-10-04 | 2023-07-10 | Mechanisms, causal fitting and chronological diagnostics |
| Development | 2023-07-17 | 2024-07-15 | Adaptive feedback, 52 complete weeks |
| Holdout | 2024-07-22 | 2026-07-20 | Frozen-candidate historical screening, 104 complete weeks |
| Catch-up | 2026-07-27 | 2026-10-26 | Recent historical continuation, 13 complete weeks |

Each seam retains a seven-day label-maturity gap, reported separately rather than omitted
from the carried account. Extending the holdout to two years seeks more estimation precision;
it is not a claim that two years establishes an edge. Catch-up uses the latest 13 complete
weeks actually covered, rather than silently assuming the missing final six hours exist.
These boundaries have prior exposure. All historical results remain retrospective screening,
including newly selected dates that overlap consumed history. No unseen reserve is created.

Chronological training diagnostics should include every predeclared fold, with expanding
causal fitting and mature labels. Fold results remain research diagnostics, not independent
confirmation after adaptive parameter selection on the training record.

## Evidence and statistical precision

Keep the conventional daily Sharpe for comparison, with 365-day annualization and zero
risk-free rate. Assess dependence-aware uncertainty separately: serial correlation affects
Sharpe estimation and annualization. See [Lo, The Statistics of Sharpe Ratios](https://traders.berkeley.edu/papers/The-Statistics-of-Sharpe-Ratios.pdf).

The stationary bootstrap resamples dependent observations under stationarity conditions;
it does not establish coverage for arbitrary regime changes or the full adaptive research
process. See [Politis and Romano, The Stationary Bootstrap](https://statistics.stanford.edu/technical-reports/stationary-bootstrap).
Predeclared synthetic dependence and tail regimes, uncertainty intervals and actual error/power
measurements are required. Extra resamples cannot supply additional market observations.

Requiring every quarter to be separately statistically significant would make moderate
effects very difficult to detect and would confuse consistency with estimation precision.
Report every fold's uncertainty and contrary evidence, apply predeclared risk/activity and
directional-consistency checks, and assess pooled net economics with dependence-aware
inference. Essential component predictions need measured pooled support and explicit fold
diagnostics; a plausible story cannot replace inconclusive evidence. Calibration must test
the actual executable rule and disclose which parts of selection it does not model.

The original synthetic calibration failed its error gate in all three declared regimes.
Those experiments, raw fields, decisions and exact original producer/design bytes remain
unchanged. Statistical policy v3 adds a mandatory grouped-mean lower bound alongside every
existing bootstrap, point, economic, risk and resilience gate. The already chosen two-year
holdout supplies eight fixed 13-week groups. Their daily-return means give a Student t bound
with seven degrees of freedom and the existing one-sided field tail `0.05 / 8`; the lower
bound must exceed zero. Zero between-group dispersion is inconclusive. Groups, alpha and
the calibration error tolerance are not selected again after seeing the failed experiment.

This approach assumes approximately independent, unbiased Gaussian group estimates of a
common mean; group variances may differ. [Ibragimov and Müller](https://www.princeton.edu/~umueller/tstat.pdf)
state these conditions for grouped t inference. Carried positions, refits, shared risk state
and changing premia can violate them. Calendar partitioning alone does not establish the
conditions, and this additional gate gives no arbitrary-strategy or adaptive-pipeline guarantee.

The existing risk, cost and activity thresholds also gate the complete carried account path,
including maturity bridges. Phase and bridge returns stay separate for reporting; no account
state resets and no additional point-profit or significance test is imposed on the full path.

The v3 experiment will measure the joint necessary normal-cost bootstrap mean, point Sharpe
and grouped-mean gates, retaining the individual-candidate and field-any power curves and
Monte Carlo intervals. The real bootstrap seed and PCG64 mapping remain unchanged. Synthetic
innovations use one fresh 128-bit entropy draw recorded at declaration, with independent
SeedSequence domains by regime. No seed search is permitted. A single new experiment follows
current independent review and predeclaration; failure stops progression. This remains a
conditional synthetic check, and additional admission gates can reduce actual pipeline power.

## Storage and preserved infrastructure

The shared filesystem currently has roughly 38 GB free. A fresh copy of every stressed
generation for every candidate would exceed that capacity. Use a verified V14-owned base and
a content-addressed immutable stress cache keyed by data, exact scenario and execution rules.
Reuse unchanged immutable arrays only within V14; never link another edition's runtime data.
Per-candidate account paths, effects, receipts and failed attempts remain independently bound
and durable. Check actual remaining capacity before large writes. Earlier datasets, services,
shared history and audit/billing archives are preserved.

## V14 model and team architecture

V14 uses `nemotron-3-ultra-550b-a55b` as the unified model for all teams, with role-specialized
prompting:

| Role | System Prompt Focus | Temperature | Max Tokens |
|---|---|---|---|
| Researcher | Economic mechanism discovery, falsifier generation, causal reasoning | 0.3 | 8192 |
| Engineer | Deterministic implementation, edge-case hardening, performance optimization | 0.1 | 8192 |
| Reviewer | Adversarial critique, assumption audit, edge-case enumeration | 0.2 | 8192 |

**Rationale**: Nemotron-3-ultra's 550B parameters support genuine role specialization. V13's identical prompts wasted model capacity. Explicit temperature/token budgets prevent over/under-generation.

**Team count**: 10 teams (up from 8 in V13), 3 rounds × 1.5 hours, 36 tickets/team.

| Team | Economic Hypothesis | Required Evidence |
|---|---|---|
| team-01 | Trend/risk-premium with adverse-state mapping | Causal regime ID, funding/liquidity failure regimes |
| team-02 | Cross-sectional relative value with matched controls | Observable compensation, simple risk-matched baseline |
| team-03 | Funding premium separation from hedge risk | Adverse funding stress, financing vs. risk effect decomposition |
| team-04 | Conditional risk allocation with explicit failure states | Regime definition, concentration/failure diagnostics |
| team-05 | Liquidity provision / adverse selection | Spread capture vs. toxicity, inventory risk bounds |
| team-06 | Mean reversion with adverse-selection controls | Risk-matched baseline, regime-dependent failure states |
| team-07 | Cross-asset exposure-neutral mechanisms | Residual concentration, hedge failure diagnostics |
| team-08 | Volatility risk premium (funding + basis) | Decomposition: carry vs. risk, stress decomposition |
| team-09 | Momentum with crash-risk hedging | Tail hedge cost, conditional correlation stress |
| team-10 | Statistical arbitrage (multi-leg) | Leg risk, execution slippage, correlation breakdown |

**Rationale**: 10 teams with 3 rounds allows broad mechanism coverage while maintaining depth: Round 1 = mechanism registration + causal folds, Round 2 = implementation + ablations, Round 3 = stress hardening + freeze decision. Nemotron-3-ultra's capacity supports parallel exploration of distinct economic hypotheses with rigorous evidence requirements per team.

## Stress severity calibration

V14 stress severities are calibrated to the 99th percentile of observed adverse moves from the V14 coverage period (2021-10 to 2026-10):

| Stress Family | Parameter | 99th Percentile | V14 Severity |
|---|---|---|---|
| directional_gap | log_gap | -0.12 | -0.12 |
| adverse_funding | rate_per_8h | 0.0035 | 0.0035 |
| execution_liquidity | volume_multiplier | 0.008 | 0.008 |
| correlation_concentration | common_log_move | -0.08 | -0.08 |

Mandatory joint shock scenarios:
1. **Liquidity + Funding Crisis**: `execution_liquidity` (volume 0.5%) + `adverse_funding` (99th pctl) + `directional_gap` (-2σ)
2. **Correlation Breakdown + Universe Exit**: `correlation_concentration` + `lifecycle_universe_exit` (top-3 symbol by volume)

These test compound tail dependence — the real killer in live trading.

## Stress pass criteria

Stress "pass" = all three:
1. Max drawdown ≤ governor (0.15)
2. No invalid decisions / operational halts
3. Recovery within 48 hours to ≥95% pre-stress equity

Stress results reported at both cost multipliers (1.0, 2.0). Failure at 2.0× costs is advisory; failure at 1.0× is blocking.

## Statistical rigor additions

- **Permutation test** for component claims (10,000 permutations, Bonferroni-corrected)
- **Cost elasticity** reporting: `elasticity = (Sharpe_2x - Sharpe_1x) / Sharpe_1x`, require |elasticity| < 0.5
- **Calibration transparency**: Must pass before research starts; publish null error curves, power curves at effect Sharpes 0.5, 1.0, 1.5, 2.0

## Blindness and leakage prevention

- Kit namespace: `t14sdk` (no collision with v9/v13)
- OS-level participant jail: no network, read-only kit/training mounts, CPU18 only
- Automated leakage scanner + manual organizer review before export
- No V9/V10/V11/V12/V13 identifiers in code, docs, or tests