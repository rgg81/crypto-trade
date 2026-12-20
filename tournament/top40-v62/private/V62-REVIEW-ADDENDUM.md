# V62 Independent Review Addendum (Companion to `V61-REFLECTION.md`)

**Organizer-only · 2026-12-20 · Independent audit of `V61-REFLECTION.md`, `feasibility.py`, `design.json`, and V61 closeout evidence**

> **Evidence & Firewall Discipline.**
> - **Evidence class:** `retrospective_screening` (organizer-only; never participant-visible; never enter team kits, lane prompts, or strategy templates).
> - **Zero-leakage rule:** Every V62 recommendation below derives either from **internal code/math contradictions** (`feasibility.py`, `design.json`, `PARTICIPANT-RULES.md`), **IS-side process/selection evidence** (`is-report.md`, `deep-dive-sealed-ranking.json`), or **generic quantitative finance principles** — NEVER by tuning thresholds, fold boundaries, or synthetic tapes to mirror `2025-H2 / 2026` Holdout or Catchup shapes.
> - **Non-interference:** Committed V61 closeout files (`V61-REFLECTION.md`, `design.json`, `field-closeout/*`) are untouched; this file is a standalone companion brief for the V62 iteration.

---

## 1. Executive Verdict on `V61-REFLECTION.md`

`V61-REFLECTION.md` is commendably rigorous on evidence hygiene: it refuses post-reveal threshold tuning, honestly flags the burned fixed-calendar windows, correctly diagnoses the single-window Catchup defect (`P1`: `capture >= round(2/3 * 1) = 1`), and identifies the two highest-leverage structural reforms (`P2`: regime-conditional specialists; `P3`: reachable Stage-2 ensemble formation).

However, a direct code-and-data audit of `src/crypto_trade/tournament/v61/feasibility.py`, `tournament/top40-v61/design.json`, `PARTICIPANT-RULES.md`, `field-closeout/is-report.md`, `field-closeout/holdout-field.json`, and `field-closeout/catchup-field.json` reveals **five critical structural causes of V61's 0/36 IS and 0/12 OOS failure that `V61-REFLECTION.md` missed — including an invalid `I1` feasibility proof — plus two leakage/efficacy cautions on `P0` and `P4`.**

---

## 2. Five Critical Blind Spots Found in the Code & Closeout Data

### Finding 1 — The `I1` Feasibility Proof Is Invalid (`V61`'s Law Was Never Proven Satisfiable by Any Legal Book)

`V61-REFLECTION.md` §3 asserts:
> *"I1 feasibility-before-freeze: the law was satisfiable by causal witnesses at freeze time... Conclusion: V61's 0/12 is the first edition where 'no winners' is a market/evidence finding rather than a rules bug."*

Inspecting `src/crypto_trade/tournament/v61/feasibility.py` (lines 97–225) refutes that conclusion. The passing witnesses (`hybrid_gated_vol` / `throttled_hybrid`) violate **five separate rules** that real participants must obey:

1. **Illegal `net_to_gross_ratio` (`1.00` vs legal cap `0.50`):** `weights` in `feasibility.py` is 100% long-only (`weights >= 0`, so `|net|/gross = 1.00`), and `feasibility.py:198` passes `declared_net_ratio=None`, bypassing the `net_ratio_ceiling = 0.50` check entirely. Real participants must carry at least `25%` of gross **short** at all times (`S >= L/3`).
2. **A synthetic `+20.0%/yr` risk-free carry subsidy (`feasibility_carry_daily: 0.0005`):** `design.json:706` sets `"feasibility_carry_daily": 0.0005` (`5 bps/day` compounded over 365 days = **`+20.03%/yr`** zero-volatility, zero-cost free return), added at `feasibility.py:183-190` whenever `prev_labels == "crash"` or `weights <= 0.05`.
3. **Sign-inverted crypto funding logic:** The comment at `feasibility.py:184-186` justifies that gift by claiming the witness *"carries a small perp short and harvests the strongly negative crash-block funding."* In USD-M perpetual futures, **negative funding means shorts PAY longs** — carrying a short during negative crash funding bleeds carry rather than earning `+20%/yr`.
4. **Zero real execution frictions:** `feasibility.py` rebalances **daily** with **`0 bps` fees, `0 bps` slippage, `0h` execution delay, and `0` position stops** — whereas real participants rebalance **weekly (Monday only)** with **`3h` delay**, mandatory **`[3%, 18%]` intrabar stops**, and **`2×` taker costs (`15 bps` one-way = `30 bps` round-trip; `25 bps` on stop-outs)**.
5. **Missing mandatory certification gates:** `feasibility.py:218` checks only `scorecard`, `block_sign`, `dd`, `worst_day`, `exposure`, and `beta` — never `crisis_fold_resilience`, `P2` mechanism attribution, `P6` synthetic rally capture at `2×` costs, or the 8-shock stress suite.

Meanwhile, **`0 of 36` real participant rounds passed the IS ladder (`is-report.md`)**. Therefore, V61's `0/12` cannot be attributed solely to the 2025-H2 market regime — **the legal participant law was never proven feasible on the real engine.**

### Finding 2 — The Over-Constrained Risk Squeeze Drove 12/12 Teams to `beta ≈ 0.00` (Making Rally Capture Mathematically Impossible)

Across both `holdout-field.json` and `catchup-field.json`, **every single one of the 12 teams** — including all three `trend` teams and both `convex_vol_breakout` teams — collapsed to market neutrality and tiny risk footprint:
- **Realized `beta` across all 12 teams:** **`-0.04` to `+0.04`** in Holdout; **`-0.03` to `+0.04`** in Catchup.
- **Realized `book_vol` in Catchup:** **`0.6%` to `10.5%`** (median `~5.8%`) versus **`72.3%`** annualized basket vol (`vol_footprint` `0.9%–14.6%`); IS median `gross ≈ 0.33` (`0.18–0.47`).

**The arithmetic squeeze:**
- In 24/7 crypto perpetuals (`~72%` basket vol, `-15%` to `-25%` single-day crash tails, plus 14 synthetic crashes up to `1.5×` severity), forcing **weekly Monday-only rebalancing (`168h` blind)** + **`worst_day <= 4.0%`** + **`crash_dd <= 10.0%`** + **`max_dd <= 12.0%`** + **`|net|/gross <= 0.50`** + **hard `15%` carried halt** leaves any book with `beta > ~0.15` exposed to sudden-death failure.
- Every rational agent therefore drove `beta → 0` and `gross → 0.30` to survive the downside walls — and immediately became mathematically unable to clear:
  - `rally_min_raw_capture = 8%` (`+2.4%` in one quarter on a `+30%` rally), and
  - `P6` synthetic rally floor: **`>= 15%` net of `2×` costs** on `+30%` rungs (`+4.5%` in 13 weeks = `+18%` annualized, i.e., a **`+1.5σ` idiosyncratic quarterly shock** for a `6%`-vol, `beta = 0` book!).

### Finding 3 — `P2` (Mechanism Registry) and `P6` (Rally Participation) Form a Literal Catch-22

In `design.json:536-553`:
- `neutral_relative_value` is required by `P2` to earn from beta-neutral cross-sectional dispersion (`min_high_dispersion_share: 0.45`).
- `carry` is required by `P2` to earn from hedged funding (`min_funding_pnl_share: 0.30`).
- `regime_gated_mean_reversion` is explicitly capped by `P2` at `max_rally_regime_share: 0.50` (*"must NOT behave like a rally-beta book"*).

Yet `P6` and Section 3 require those exact same families to capture directional rallies (`>= 8%` raw real / `>= 15%` net of `2×` synthetic) or forfeit all-weather certification and paper promotion via `capital_preservation_sleeve`.

**Direct proof in `holdout-field.json`:** `team-02 r1` (`neutral_relative_value`, `beta = -0.04`) passed **every single Holdout phase gate (`phase_gates = []`, `+2.9%` 1× / `+1.5%` 2×, Sharpe `+0.60`, DD `5.2%`)**, missed `P5` materiality by `0.1%` (`2.9%` vs `3.0%`), and was blocked by `rally_participation` despite being assigned to a **beta-neutral** family! Across the field, `11/12` were blocked on `rally_participation` and `9/12` on `mechanism_consistency`.

### Finding 4 — Selection & State-Carry Bugs Sabotaged Holdout/Catchup Evaluation

1. **Broken earlier rounds were nominated over clean Round-3 repairs (`7 of 12` teams):** Look at `deep-dive-sealed-ranking.json` vs `is-report.md`:
   - `team-01` entered Holdout with **`r1`** (failed `net_exposure`, `full_account_safety`, `crisis_fold_resilience`, `wfReg = F:ral`, `dev1x = 0.48`) instead of **`r3`** (`Sh1x = 1.64`, `Sh2x = 1.54`, `dev1x = 0.80`, `8/8` folds, `wfReg = PASS`).
   - `team-04` entered with **`r1`** (9 failed gates, `4/8` folds) instead of **`r2`** (`wfReg = PASS`, `6/8` folds).
   - Overall, `6/12` nominated books still breached `net_exposure > 0.45` in Catchup (`0.46–0.56`) because the nested-fold ranker scored rounds without hard-filtering structural violations first!
2. **`P1` nested sealed folds (`fold-2`, `fold-4`, `fold-7`) are not physically hidden:** Because `/work/data/training` exposes the entire `2021-10-04 .. 2024-07-08` tape locally via `TrainingData()`, withholding `fold-2` (FTX) and `fold-7` (Q1 2024 rally) only from host feedback does not stop local curve-fitting — it merely misaligns the round-selection ranker.
3. **`carried_account_drawdown` contaminated OOS phase tests:** Carrying equity and high-water marks continuously across `Training/Dev → Holdout → Catchup` meant `team-03 r3` (`12.39%` Dev DD) and `team-07 r3` (`13.66%` Dev DD) entered Holdout right against the `15%` hard account halt. Small Holdout losses (`-3.7%` and `-2.0%`) triggered permanent account halts (`+0.0%` flat in Catchup), while `team-08` was trapped in `drawdown_risk_scale` at `0.6%` vol (`vol_footprint = 0.9%`), conflating prior-phase path dependence with OOS signal generalization.

### Finding 5 — Model Monoculture + Severe Multiple-Testing Degrees of Freedom

- **Zero model diversity:** `design.json:719-795` shows all `12 of 12` teams ran the exact same model (`alibaba/auto(max)`), driving correlated architectural habits across lanes.
- **High parameter-to-sample ratio:** `max_tunable_params = 8` × `36` host evaluation tickets (plus unlimited local `stress_lab.py` runs) on `~156` weekly training bars (`2021-10..2024-07`) yields `<20` weekly observations per parameter — textbook overfitting fuel (`dev Sharpe 0.9 → 1.4`, `IS→Holdout corr 0.33`, `10/12` sign flips).

---

## 3. Critique of `V61-REFLECTION.md`'s Priority Brief (`P0–P7`)

| Item | Assessment | Adjustment Needed for V62 |
|---|---|---|
| **P0** *(Stop asking spent history to certify; promote on forward paper)* | **Right on certification, risky if done alone.** | Forward paper *is* the true unburned certification tier, **but** launching IS-selected strategies directly to 6 months of paper trading without fixing the `10/12` sign-flip drivers (Findings 1–5 + blind second-universe validation) wastes 6 months watching overfit books bleed live. Pair P0 with **Tier-2 blind out-of-universe validation (`U2`)** before live paper launch. |
| **P1** *(Minimum `n >= 3` windows for `round(f·n)`)* | **Strongly endorse (mandatory fix).** | Require `n >= 3` classified windows before any fraction gate binds; report `underpowered` otherwise. |
| **P2** *(Score regime-conditionality as first-class)* | **Strongly endorse (core quant truth).** | Go further: **decouple specialist sleeve mandates from all-weather portfolio mandates** (kill the `P2` vs `P6` Catch-22 explicitly in `design.json`). |
| **P3** *(Make Stage-2 ensemble reachable)* | **Strongly endorse (highest alpha-per-risk lever).** | Build Stage-2 blindly from **structurally-clean IS-passing specialists across `>= 3` families**, with inverse-vol / risk-parity weighting and **pre-trade position netting** (cuts `2×` turnover drag `30%–50%`). |
| **P4** *(Rotate folds so a visible sub-era ends in a `2025-H2` shape)* | **Caution — subtle organizer-side leakage!** | **Do NOT tailor fold shapes or stress scenarios to mirror `2025-H2`.** Achieve regime-break robustness 100% leak-free via generic symmetric stresses (`0.2×` funding compression, `ρ → 0.90` correlation spike, `0.5×/2.0×` vol scaling, sign-mirrored tape) and purged multi-regime minimax CV across all historical `<= 2025-06` eras. |
| **P5, P6, P7** *(Power budget, keep working guards, live paper headline)* | **Endorse with one caveat on P6.** | Keep all blindness/kit/authority/not_run guards, **but replace** `I1` (`feasibility.py`) with a real engine-replay witness — do not carry the fake-carry feasibility script forward. |

---

## 4. Concrete Zero-Leakage Blueprint for V62

### Pillar A — Make the Law Honest & Architecturally Coherent
1. **True Engine-Replay `I1` Certificate:** Remove `feasibility_carry_daily` and the toy daily simulator in `feasibility.py`. Require `I1` to run **real legal `t62sdk` Python strategy files** through the **exact coupled hourly engine** (`1×` & `2×` costs, real funding, real delay, real stops, `|net|/gross`, `P2`, `P6`, 8 shocks). Do not freeze V62 unless at least 2 simple legal causal baselines (or 1 blind Stage-2 ensemble of legal specialists) pass every IS gate on the real engine.
2. **Two-Tier Mandate Separation (Specialists → All-Weather Ensemble):**
   - **Market-neutral sleeves (`neutral_relative_value`, `carry`, `regime_gated_mean_reversion`):** Cap `|beta| <= 0.15`; **exempt from directional rally capture**; grade on `2×`-cost Sharpe, `DD <= 8%`, multi-regime block sign across dispersion/funding states, `P2` attribution, and capacity AUC.
   - **Directional / convexity sleeves (`trend`, `convex_vol_breakout`):** Relax or remove `net_to_gross_ratio` (`0.50 → 0.80` or rely on `|net| <= 0.45` + `|beta| <= 0.50` directly) and allow **daily (`24h`) risk/exposure/stop adjustments** (under a hard turnover cap `<= 52×–104×/yr`) so directional sleeves aren't forced to `beta = 0.00` by 168-hour blind holds.
   - **Stage-2 Blind Ensemble owns the All-Weather Scorecard:** Apply the joint Crash + Rally + Chop scorecard, `>= 3%` materiality, and `>= 60%` block sign to the pre-registered Stage-2 composite of `>= 3` orthogonal IS-qualified specialists (with pre-trade weight netting).
3. **Clean Phase Boundaries & Structural-First Nomination:**
   - Reset account equity and high-water mark cleanly at the start of each sealed evaluation phase (`Holdout`, `Catchup`), reporting carried-path survival separately so prior-phase drawdown never halts an OOS test.
   - Enforce all hard structural safety gates (`net_exposure`, `net_to_gross_ratio`, `full_account_safety`, `crisis_fold_resilience`) as **mandatory prerequisites** before round selection — broken `r1` drafts must never outrank clean `r3` books.
   - Fix `P1` physical isolation: if an organizer-only validation fold is used, mount it strictly **outside** `/work/data/training` (e.g., reserve the final chronological year `development` strictly organizer-side, or replace hidden intra-training folds with transparent 4-regime minimax selection over all mounted IS quarters).

### Pillar B — Cure the `10/12` Sign-Flip Problem (Zero Leakage)
4. **Shrink Overfitting Degrees of Freedom:**
   - Lower `max_tunable_params` from `8` → **`4–5`**.
   - Lower `evaluation_tickets_per_team` from `36` → **`10–12`**, track total local + host looks (`N`), and add a **Deflated Sharpe / tries bar** (`t >= max(2.0, sqrt(2 ln N))`) alongside **worst-regime minimax scoring** (penalize weakest sub-era rather than rewarding mean Dev Sharpe).
   - Add **Signal-First Rank-IC Feedback:** Report per-quarter cross-sectional Rank IC and ICIR in `feedback.md`; require positive Rank IC persistence across `>= 65–70%` of IS quarters before tuning risk overlays.
   - **Break model monoculture:** Mix **3–4 distinct LLM model families** across the 12 lanes instead of `12/12 alibaba/auto(max)`.
5. **Realistic Execution Economics & Free Point-in-Time Binance Futures Features:**
   - **Execution calibration:** Weekly rebalances graded at `2×` taker (`30 bps` round-trip) + `3h` delay + `25 bps` intrabar stop-outs destroy almost all genuine medium-horizon crypto alpha. Model realistic **maker/limit + taker fallback (`2–3 bps` base / `6–8 bps` stressed `2×`)** and encourage Garleanu-Pedersen **no-trade / rank-hysteresis buffers**.
   - **Enrich `ctx` with free point-in-time Binance Futures positioning data (`<= t-1`):** Add historical **Open Interest (`openInterestHist`)**, **Mark-vs-Index Basis (Spot–Perp Premium)**, **Top-Trader Long/Short Account & Position Ratios**, and **BTC/ETH Dominance**. These directly sense leverage crowding and carry compression causally (where OHLCV+funding alone goes blind).
   - **Generic, Leak-Free Scale-Invariance Stress Suite (built strictly on `<= 2025-06`):** Add four regime-agnostic structural stresses: (i) **Funding Compression (`0.2×` funding magnitude)**, (ii) **Cross-Sectional Correlation Spike (`ρ → 0.90`)**, (iii) **Volatility Scaling (`0.5×` & `2.0×`)**, and (iv) **Sign-Symmetric Mirrored Tape**. This forces rank/percentile-normalized, scale-free models without leaking a single fact about `2025-H2+`.

### Pillar C — A Leak-Free 4-Tier Validation Pyramid (Solving the Burned-Holdout Problem)

Because `2025-07-21 → 2026-11-24` on Top-40 has been opened across six editions (`v52/v54/v56/v57/v58/v61`), regain **truly unburned pre-paper generalization testing** without waiting on calendar time by adding a **strictly blind Second Universe (`U2`)**:

| Tier | Universe / Window | Participant Blindness | Role in V62 |
|---|---|---|---|
| **Tier 1 — Multi-Regime IS Research** | Top-40 Binance USD-M (`2021-10 → 2025-06`), purged/embargoed CV + generic scale-invariance stresses | Visible IS; real unmounted dev tail if kept | Specialist qualification, Rank-IC persistence, 4-regime minimax selection, true engine `I1` witness, Stage-2 ensemble construction. |
| **Tier 2 — Blind Second Universe (`U2`)** *(NEW — Unburned!)* | **Ranks `41–100` liquid USD-M perpetuals** (strictly disjoint from Top-40!) and/or **Bybit/OKX perpetuals** over `2022–2025` | **100% blind** (never seen by teams or burned by V52–V61) | **Unburned pre-paper generalization gate.** Genuine economic mechanisms (`trend`, `NRV`, `carry`, `vol_breakout`) must transfer zero-shot to `Ranks 41–100` / cross-venue perps; memorized Top-40 curve-fits collapse immediately. |
| **Tier 3 — Burned Historical Sanity Screen** | Top-40 (`2025-07 → 2026-11`), fresh `100k` equity per phase, `P1` (`n >= 3`) fixed | Blind to participants; organizer-known | `retrospective_screening` diagnostic **only** (never tune to it; catastrophic-break sanity check). |
| **Tier 4 — Prospective Paper Clock (`2026-12+`)** | Live Top-40 USD-M feed, pre-registered 6-month / `>= 2`-regime contract | Strictly unburned future | **Official certification & capital-promotion authority**, led by the **Stage-2 Blind Ensemble** + top Tier-2-confirmed specialists. |

---

## 5. V61 → V62 File & Config Migration Checklist

1. **`src/crypto_trade/tournament/v61/feasibility.py` → `v62/feasibility.py`**: Remove `feasibility_carry_daily` and toy daily weights; wire true coupled-engine replay of `>= 2` legal causal reference strategies (and 1 Stage-2 ensemble) covering `1×`/`2×` costs, `|net|/gross`, `P2`, `P6`, and 8 shocks.
2. **`tournament/top40-v62/design.json`**:
   - Split sleeve rules (`neutral_relative_value`/`carry`/`regime_gated_mean_reversion` exempt from directional rally capture; `trend`/`convex_vol_breakout` allowed `net_ratio_ceiling = 0.80` + daily risk updates).
   - Add `minimum_regime_windows: 3` (`P1`), lower `max_tunable_params: 5`, lower `evaluation_tickets_per_team: 12`, diversify `roster.assignments` across multiple LLM families, recalibrate maker/taker stress costs, and reset equity at phase boundaries.
   - Lower Stage-2 formation prerequisites to structurally-clean IS-passing specialists (`>= 3` families) with pre-trade weight netting.
3. **Ranker / selector**: Hard-filter structural-gate failures (`net_exposure`, `full_account_safety`, `crisis_fold_resilience`) before scoring rounds; add Rank-IC persistence and Deflated Sharpe (`√(2 ln N)`) diagnostics to `feedback.md`.
4. **Data & stress harness (`stress_lab.py` + store)**: Add free point-in-time Binance Futures OI / basis / long-short ratio features; add generic `0.2×` funding compression, `ρ → 0.90` correlation spike, and `0.5×/2.0×` vol scaling stresses; build the strictly blind **`U2` (`Ranks 41–100` / cross-venue perps)** validation store.
