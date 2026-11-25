# V14 Improvement Proposal — Generalization-First Crypto Tournament

## Executive Summary

V13 established rigorous generalization gates, chronological evidence requirements, and blind participant isolation. V14 builds on this foundation with **nemotron-3-ultra-550b-a55b** as the unified model for all teams, targeting **real-trade generalization** as the north star. This proposal identifies 12 concrete improvements across model utilization, evidence architecture, stress realism, and operational resilience.

---

## 1. Model & Research Architecture

### 1.1 Unified nemotron-3-ultra-550b-a55b with Role-Specialized Prompting

**V13**: 8 teams × `gpt-6.1-sol` with `max` reasoning, identical role prompts (researcher/engineer).

**V14 Proposal**: Single model, **role-differentiated system prompts** with explicit capability targeting:

| Role | System Prompt Focus | Temperature | Max Tokens |
|------|---------------------|-------------|------------|
| Researcher | Economic mechanism discovery, falsifier generation, causal reasoning | 0.3 | 8192 |
| Engineer | Deterministic implementation, edge-case hardening, performance optimization | 0.1 | 8192 |
| Reviewer | Adversarial critique, assumption audit, edge-case enumeration | 0.2 | 8192 |

**Rationale**: Nemotron-3-ultra's 550B parameters support genuine role specialization. V13's identical prompts wasted model capacity. Explicit temperature/token budgets prevent over/under-generation.

### 1.2 Expanded Team Count, Increased Depth

**V13**: 8 teams, 2 rounds × 1 hour, 24 tickets/team.

**V14 Proposal**: **10 teams**, 3 rounds × 1.5 hours, 36 tickets/team.

| Dimension | V13 | V14 | Reasoning |
|-----------|-----|-----|-----------|
| Teams | 8 | 10 | Broader mechanism coverage + nemotron quality |
| Rounds | 2 | 3 | Explicit mechanism → implementation → stress-hardening phases |
| Active time/round | 3600s | 5400s | Nemotron needs more context for complex causal reasoning |
| Tickets/team | 24 | 36 | Mandatory diagnostics + exploration + stress validation budget |

**Team assignments** (pre-registered, distinct economic hypotheses):

| Team | Economic Hypothesis | Required Evidence |
|------|---------------------|-------------------|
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

### 1.3 Mandatory Reviewer Role Per Team

Each team gets a **dedicated reviewer** (same model, reviewer prompt) that:
- Runs after Round 1 (mechanism audit)
- Runs after Round 2 (implementation vs. registration audit)
- Produces signed findings that gate Round 3 / freeze

Review findings become **required evidence** in submission package (not optional).

---

## 2. Evidence Architecture Improvements

### 2.1 Mechanism Registration → Executable Contract

**V13**: Registration records predictions; comparisons executed later; no binding between claim and control.

**V14 Proposal**: **Executable mechanism contract** at registration:

```json
{
  "mechanism": { ... },
  "components": [
    {
      "id": "trend_following",
      "kind": "forecast",
      "essential": true,
      "control": "strategy.config.trend_lookback",
      "prediction": { "metric": "mean_net_return", "direction": "increase", "minimum_effect": 0.00003 },
      "falsifier": "Returns revert to zero or negative when volatility > 2σ and funding < -0.01%",
      "executable_tests": [
        {"kind": "ablation", "control_source": "...", "control_config": {...}, "period": "...", "cost_multiplier": 1.0},
        {"kind": "ablation", "control_source": "...", "control_config": {...}, "period": "...", "cost_multiplier": 2.0},
        {"kind": "simple", ...},
        {"kind": "negative", ...}
      ]
    }
  ]
}
```

**Key change**: Comparator sources/configurations **frozen at registration**, not at evaluation. Host executes all comparisons; participant cannot substitute.

### 2.2 Causal Fold Validation as Hard Gate

**V13**: Chronological folds declared; results reported but not gating.

**V14 Proposal**: **Minimum 4 causal folds** with **expanding training windows**, each requiring:
- Positive net return AND positive net Sharpe
- All essential component comparisons "supported" (not inconclusive)
- Zero invalid decisions

Failure on any fold → **automatic stop** with recorded reason. No "development Sharpe rescue."

### 2.3 Out-of-Fold Economic Significance

**V13**: Bootstrap Sharpe lower bounds.

**V14 Proposal**: **Paired bootstrap on component-level effects** (not just portfolio Sharpe):

For each essential forecast component, compute bootstrap CI on `mean_net_return` difference vs. ablation control. Require:
- Lower bound > organizer minimum effect (predeclared, calibrated)
- ≥75% of folds show positive effect

This directly tests the **economic claim**, not a proxy.

### 2.4 Evidence Package Immutability

**V14**: All evidence artifacts (registrations, comparisons, reviews, stress results) written with **content-addressed storage + append-only ledger**. Any modification attempt after commitment raises `ValueError` with full audit trail. No "re-evaluate with new comparator" escape hatch.

---

## 3. Stress Testing: From Fixtures to Generative Realism

### 3.1 Stress Severity Calibrated to Historical Tail

**V13**: Fixed fixture severities (e.g., `log_gap=-0.15`, `volume_multiplier=0.01`).

**V14 Proposal**: **Data-driven stress calibration**:
1. Compute empirical 0.5%, 1%, 5% tail events from V13 coverage (2021-10 to 2026-10) per symbol
2. Set stress parameters at **99th percentile of observed adverse moves** (not arbitrary)
3. Publish calibration table in design; participants know exact severities pre-feedback

Example calibration (to be computed from actual data):
| Stress Family | Parameter | 99th Percentile | V14 Severity |
|---------------|-----------|-----------------|--------------|
| directional_gap | log_gap | -0.12 | -0.12 |
| adverse_funding | rate_per_8h | 0.0035 | 0.0035 |
| execution_liquidity | volume_multiplier | 0.008 | 0.008 |
| correlation_concentration | common_log_move | -0.08 | -0.08 |

### 3.2 Generative Stress Composition

**V13**: Single-family stresses executed independently.

**V14 Proposal**: **Joint shock scenarios** (2 mandatory):
1. **Liquidity + Funding Crisis**: `execution_liquidity` (volume 0.5%) + `adverse_funding` (99th pctl) + `directional_gap` (-2σ)
2. **Correlation Breakdown + Universe Exit**: `correlation_concentration` + `lifecycle_universe_exit` (top-3 symbol by volume)

These test **compound tail dependence** — the real killer in live trading.

### 3.3 Stress Pass Criteria: Bounded Loss + Correct Behavior

**V14**: Stress "pass" = **all three**:
1. Max drawdown ≤ governor (0.15)
2. No invalid decisions / operational halts
3. **Recovery within 48 hours** to ≥95% pre-stress equity (tests resilience, not just survival)

Stress results reported at **both cost multipliers** (1.0, 2.0). Failure at 2.0× costs is **advisory**; failure at 1.0× is **blocking**.

---

## 4. Statistical Rigor: Beyond Bootstrap

### 4.1 Grouped-Mean t as Primary Gate (Retained from V13)

V13's grouped-mean inference (8 × 13-week blocks, one-sided t, field α=0.05/8) is sound. **Retain exactly**.

### 4.2 Add: Permutation Test for Component Claims

For each essential component, run **permutation test** (10,000 permutations) on the component's OOF effect vs. ablation:
- Null: component effect = 0
- Require p < 0.05 / (components × folds) — Bonferroni across all essential claims
- Report exact p-values, not just pass/fail

### 4.3 Add: Sensitivity to Cost Multiplier

Report **cost elasticity** for each candidate:
```
elasticity = (Sharpe_2x - Sharpe_1x) / Sharpe_1x
```
Require |elasticity| < 0.5 — strategy shouldn't collapse under doubled costs.

### 4.4 Calibration Transparency

**V14**: Calibration experiment **must pass** before any research starts. Publish:
- Full null error curves per regime (with Monte Carlo intervals)
- Power curves at effect Sharpes 0.5, 1.0, 1.5, 2.0
- Explicit statement: "This calibrates the admission gate only; adaptive pipeline not calibrated"

---

## 5. Data & Calendar: Honest Boundaries

### 5.1 Explicit Maturity & Coverage Disclosure

**V14 Design Must Freeze**:
| Item | Value | Source |
|------|-------|--------|
| Data coverage start | 2021-10-04T00:00:00Z | Actual generation |
| Data coverage end (exclusive) | 2026-10-26T00:00:00Z | Last complete UTC week |
| Training end | 2023-07-10T00:00:00Z | 7-day maturity gap before development |
| Development end | 2024-07-15T00:00:00Z | 7-day maturity gap before holdout |
| Holdout end | 2026-07-20T00:00:00Z | 7-day maturity gap before catch-up |
| Catch-up end | 2026-10-26T00:00:00Z | Data coverage end |
| Prior exposure entries | 3 (V13 inheritance) | Byte-for-byte preserved |

**No silent assumptions** about missing final hours. Partial weeks explicitly marked in all reports.

### 5.2 Held-Symbol Coverage Verification

Before research, **verify** that every symbol in the declared universe has:
- ≥95% bar completeness in training period
- ≥90% funding events in development+holdout
- No symbol enters universe without 30-day mature history

Report coverage gaps; strategies using incomplete symbols flagged.

---

## 6. Operational Resilience

### 6.1 Canonical Recovery as Default (Not Exception)

**V13**: Recovery commands exist but rarely tested.

**V14**: **Mandatory recovery drill** during provisioning:
- Simulate provider timeout at 45 min → verify clock credit preserved
- Simulate worker crash at decision boundary → verify checkpoint replay
- Simulate partial stress execution → verify account continuity

Only releases passing all drills get `release.status().ready = true`.

### 6.2 Provider Admission Observability

**V14**: Every provider admission emits **structured telemetry** (JSONL) to organizer log:
```json
{"ts": "...", "team": "team-01", "round": 1, "request_id": "...", "thread_id": "...", "input_tokens": 1234, "output_tokens": 567, "latency_ms": 2341, "admission_status": "granted"}
```
No sampling. Full fidelity for post-hoc audit.

### 6.3 Budget Enforcement: Hard Stops, Soft Warnings

| Budget | Enforcement | Warning At |
|--------|-------------|------------|
| Round active seconds | Hard stop (SIGTERM) | 80% |
| Tickets per team | Hard stop (refuse new) | 75% |
| Per-request input tokens | Hard refuse | N/A (bound declared) |
| Per-request output tokens | Hard refuse | N/A (bound declared) |
| Mandatory diagnostic tickets | Reserve at start | N/A |

**No aggregate token ceiling** — meters only. Unknown charges tracked explicitly.

---

## 7. Participant Kit: Leakage-Proof by Construction

### 7.1 Kit Contents (Git-Free, Verified)

```
kit/
├── t14sdk/           # Renamed namespace (no v9/v13 collision)
│   ├── api.py
│   ├── helpers.py
│   ├── validate.py
│   ├── identifiers.py
│   ├── rpc.py
│   ├── remote.py
│   ├── worker.py
│   ├── landlock.py
│   ├── research.py
│   ├── risk.py
│   ├── transport.py  # V14-specific timeouts
│   └── client.py
├── t14data.py        # Training data access (clipped mount only)
├── bin/t14           # CLI entrypoint
├── docs/
│   ├── GENERALIZATION.md    # V14 participant rules
│   ├── API.md               # Strategy interface
│   ├── RULES.json           # Frozen public policy
│   ├── REGISTRATION.json    # Mechanism schema
│   └── WORKFLOW.md          # t14 preregister/evaluate/freeze/stop
└── manifest.json     # Content-addressed, design-bound
```

### 7.2 Leakage Audit (Automated + Manual)

Before export, run **leakage scanner**:
- No organizer paths, git hashes, prior team IDs, calibration seeds
- No V9/V12/V13 identifiers in code or docs
- No test fixtures, synthetic strategies, example configs
- No credentials, API keys, provider endpoints
- **Manual review** by organizer (not delegated)

### 7.3 Participant Jail: OS-Level Isolation

Each team runs in **dedicated user namespace** with:
- No network (except mailbox unix socket)
- Read-only kit mount
- Read-only training data mount (clipped to training end)
- Private /tmp, no access to organizer root
- CPU affinity: CPU18 only, 1 thread enforced by cgroup

---

## 8. Evaluation & Ranking: Economic Reality

### 8.1 Phase Gates (Retained + Clarified)

| Phase | Point Sharpe | Inference Required | Other |
|-------|--------------|-------------------|-------|
| Development | ≥0.5 | No | Positive net economics |
| Holdout | ≥0.75 | **Yes (grouped t + bootstrap)** | Mean lower bound > 0 |
| Catch-up | Descriptive only | No | Continuity, risk, tail, integrity |

### 8.2 Ranking: Net Sharpe + Dependence-Aware Uncertainty

**Primary**: `net_sharpe_lower_bound` (stationary bootstrap, block=14 days, field α=0.05/8)

**Tie-breakers** (in order):
1. Lower max hourly drawdown
2. Lower worst-day loss
3. Lower annualized turnover
4. Higher positive fold fraction
5. Lower cost elasticity

**Zero qualifiers = valid result**. No "best of failed" selection.

### 8.3 Paper Selection: User Decision, Not Auto

Statistical eligibility ≠ paper authority. Organizer presents **complete evidence package** per eligible candidate; user selects (or selects none). Paper trading = **observation only**, no real capital.

---

## 9. Implementation Roadmap

### Phase 1: Design Freeze (Week 1-2)
- [ ] Compute historical tail calibrations for stress severities
- [ ] Finalize calendar with actual data coverage verification
- [ ] Write frozen `design.json` (V14 schema)
- [ ] Declare calibration plan (statistical identity fixed)
- [ ] Run calibration experiment (synthetic + actual regimes)

### Phase 2: Infrastructure (Week 2-3)
- [ ] Build V14 namespace (`top40-v14` in code, `t14sdk` in kit)
- [ ] Implement reviewer role in native loop
- [ ] Add executable mechanism contract validation
- [ ] Add permutation test for component claims
- [ ] Add cost elasticity reporting
- [ ] Build leakage scanner for kit export

### Phase 3: Qualification (Week 3-4)
- [ ] Provision V14 runtime (Python 3.13, CPU18, 1 thread)
- [ ] Import & verify V14-owned data generation
- [ ] Run recovery drills (provider timeout, worker crash, partial stress)
- [ ] Qualify native route (nemotron-3-ultra transport)
- [ ] Qualify paper route (full account continuation)
- [ ] Independent review of frozen design + calibration

### Phase 4: Research (Week 4-8)
- [ ] Run 10 teams × 3 rounds sequential
- [ ] Mandatory reviewer after Round 1 & 2
- [ ] Freeze field → sealed holdout → sealed catch-up
- [ ] Publish field diagnostics (correlations, joint losses, source duplicates)

### Phase 5: Paper / Forward (Post-research)
- [ ] User selects paper candidate(s) from eligible set
- [ ] Bootstrap paper desk with full account continuity
- [ ] Forward observation with explicit evidence class

---

## 10. V14 Design Decisions Summary

| Decision | V13 | V14 | Rationale |
|----------|-----|-----|-----------|
| Model | gpt-6.1-sol | **nemotron-3-ultra-550b-a55b** | Unified, higher capacity, role specialization |
| Teams | 8 | **10** | Broader mechanism coverage + nemotron quality |
| Rounds | 2 × 1h | **3 × 1.5h** | Mechanism → impl → stress hardening phases |
| Tickets/team | 24 | **36** | Diagnostics + exploration + stress budget |
| Reviewer | None | **Per-team, 2 checkpoints** | Adversarial audit before freeze |
| Stress severity | Fixed fixtures | **99th percentile historical** | Realistic tail, not arbitrary |
| Joint stresses | None | **2 mandatory compound** | Tests compound tail dependence |
| Component test | Bootstrap portfolio | **Permutation on component effect** | Tests economic claim directly |
| Cost elasticity | Not reported | **Required, \|elast\| < 0.5** | Robustness to cost model error |
| Calibration | Conditional, post-hoc | **Mandatory pre-research gate** | No research on uncalibrated gates |
| Recovery | Commands exist | **Drills mandatory for release ready** | Operational resilience proven |
| Kit namespace | t13sdk | **t14sdk** | No collision, clean identity |
| Evidence class | retrospective_screening | **Explicit per-phase disclosure** | Honest about what's unseen |

---

## 11. Risks & Mitigations

| Risk | Likelihood | Impact | Mitigation |
|------|------------|--------|------------|
| Nemotron transport not qualified | Medium | Blocks research | Qualify native route in Phase 3 before any team starts |
| Calibration fails error gate | Medium | Delays research | Pre-declare synthetic fixture seed; one fresh experiment only |
| 10 teams strains review capacity | Medium | Shallow reviewer audits | Reviewer runs in parallel; findings template standardized |
| Stress severity too harsh | Low | Zero qualifiers | 99th percentile = observed reality; zero qualifiers is valid |
| Participant leakage via model | Low | Invalidates blindness | OS jail + no network + leakage scanner + manual review |

---

## 12. Acceptance Criteria for V14 Launch

1. **Design frozen** (`design.json` state=frozen, all required fields present)
2. **Calibration passed** (null error ≤ 0.075 in all 3 regimes, power curves reported)
3. **Native route qualified** (nemotron transport, CPU18, 1 thread, toolchain pinned)
4. **Paper route qualified** (full account continuation across seams verified)
5. **Independent review complete** (design + calibration + route qualifications)
6. **Kit exported & verified** (leakage scan clean, manifest binds frozen design)
7. **Recovery drills passed** (3 scenarios, clock/ticket/account preserved)
8. **Authorization records** (phase-bound, recorded before each opening)

Only after all 8 → `research_authorized = true`.

---

*This proposal is a design document. It does not freeze V14 criteria or authorize research. The frozen `design.json` and calibration receipt are the only launch authorities.*