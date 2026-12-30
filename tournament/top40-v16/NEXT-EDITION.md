# Top 40 V17 assessment: what V16 cost and what to change

Written at the close of V16, after the field, the extended catch-up and the paper promotion. Every
item is tied to something that happened in this edition. The private working note
`private/V17-IMPROVEMENTS.md` is the earlier draft; this file supersedes it and keeps its items that
still stand.

## 1. What V16 produced

- A twelve-team field across three model families (4 DeepSeek `deepseek-v4.1-flash-1017`, 4 Qwen
  `qwen4-max`, 4 GLM `glm-5.3`), 36 rounds, all closed and measured.
- Four books that clear every book gate: team-01, team-05, team-06 and team-08.
- An extended catch-up to `2026-11-24` that separates them: team-05 +9.9% at 3.06 Sharpe,
  team-06 +2.6% at 1.30, team-08 +0.9% at 0.99, team-01 −0.3% at −0.23.
- Four simulated paper desks continuing those exact books, with seam parity proved on the
  checkpoint, the hourly equity, all 229 weekly books and every fill.

The research machinery is sound. The cost was everything around it.

## 2. V17 priorities: spend the clock on research, and make books work in every regime

Three asks, in order of importance: books that perform in **any market condition**, time spent
**mainly on research**, and a **fast process with few bugs**. V16's record answers all three, and the
first answer is a design contradiction, not a bug.

### 2.1 The current gates forbid all-weather performance

V16 requires `|market beta| <= 0.15` and `|net exposure| <= 0.05`. A book that satisfies both is
structurally market-neutral: it **cannot capture a rally, by construction**. The record shows exactly
what that costs (holdout figures from the edition record; catch-up re-verified from the release):

| window | basket | best book | what neutrality did |
|---|---|---|---|
| V14 holdout (crash) | -70.4% | -1.2% | preserved capital, beat the basket by ~69 pts, yet failed the absolute Sharpe gate |
| V16 holdout (down) | -22.7% | +6.3% | every book positive, yet every book failed the 0.75 holdout gate |
| V16 catch-up (rally) | +55.8% | +9.9% | neutral books captured ~1/6 of the rally; team-01 went negative when the last month reversed -11% |

Two failures, one cause:

- **In a crash** the absolute-Sharpe gate rejects books that did the right thing (preserve capital).
  In V14 the development-Sharpe vs holdout-return correlation was **-0.58**: the ranking inverted.
- **In a rally** the neutrality cap limits upside to carry + alpha, so a +77% quarter yields +0.9% to
  +9.9%. The book is not broken; the constraint forbids it from participating.

A single absolute net-Sharpe on one fixed calendar cannot express "perform in any condition", because
the regime dominates the number and the neutrality constraint removes the rally leg entirely.

**Change - evaluate by regime, and let the design express direction within a risk budget.**

1. Split the evaluation calendar into labelled regimes (crash / rally / chop) derived from the
   basket's own path, frozen before the field. Qualify on a regime-conditional bar, not one blended
   Sharpe:
   - crash: capital preservation - drawdown and worst-day within budget, and beat the basket by a
     declared margin;
   - rally: participation - capture a declared fraction of the basket's upside (this requires
     permitting controlled beta);
   - chop: positive net carry/alpha after costs.
2. Replace the hard neutrality cap with a **risk budget**: allow `|beta|` up to a declared ceiling
   (a starting point, not a frozen value: 0.5) and net exposure up to a declared ceiling, gated by
   crash-regime drawdown and worst-day rather than by neutrality. Neutrality becomes one admissible
   strategy, not the only one.
3. Keep the worst-cost view and the activity floor; print the regime table in every report so a
   reader sees crash / rally / chop side by side, never a single blended Sharpe.

**Acceptance.** A book can qualify by preserving capital in the crash regime AND participating in the
rally regime; the default template still passes; no published ranking is a single absolute Sharpe
across regimes.

**Risk, stated plainly.** Permitting beta reintroduces the drawdown risk the neutral design removed.
The crash-regime drawdown and worst-day gates are what keep it honest, and they must be calibrated on
the actual crash windows, not on the blended path. This is a deliberate trade: all-weather
performance is not achievable under a hard neutrality cap, and V16 proved it.

### 2.2 Spend the clock on research, not on measurement and rebuilds

Where a team's wall time actually went in V16:

- research clock: 5,400 s x 3 rounds = 4.5 h of thinking per team;
- full measurement: 50-70 min per evaluation, run repeatedly during research;
- organizer rebuilds: ~25 min per calibrate -> kit -> release, four times in one evening for data
  fixes that touched no criterion;
- bug-fixing and restarts: six rounds (~8 h) discarded on the fold-beta fix; the whole field
  restarted once on the tolerance change.

The research clock is the scarce, valuable resource; measurement and rebuilds are overhead that
should be minutes, not hours.

**Changes (speed):**

1. **Fast research feedback, full measurement only at qualification.** During research, measure on a
   declared short window (or a cached prefix + tail) so a team gets a verdict in minutes and iterates
   many times per clock. Reserve the full multi-year, both-cost-view, stress measurement for the
   qualification submission. This turns the 50-70 min loop into a minutes loop and multiplies research
   iterations per team.
2. **Cache the deterministic prefix.** The replay from origin to a frozen cutoff is deterministic;
   commit its checkpoints and frames once, verify the seam, and replay only the increment for research
   feedback and paper cycles. This respects the engine's rule: it is measurement caching with a seam
   check, not learned-state continuation.
3. **Decouple calibration from data identity** (section 4.3) so a data extension re-derives the
   release in minutes, not 25.
4. **Freeze infrastructure before the field** (section 4.1 conformance gate). A bug found during a
   live field costs a restart; a bug found on a synthetic root costs minutes.

**Acceptance.** A research iteration (edit -> measure -> feedback) completes in single-digit minutes;
a data extension re-derives the release in minutes; no field round is discarded to an infrastructure
defect after the conformance gate is green.

### 2.3 Avoid bugs by construction, not by detection

V16's bugs were not random; they were the same class repeated: a derived quantity computed after the
thing that reads it (beta after the gates), a table in the wrong order that passes every hash check
(funding), a rule reimplemented instead of reused (universe), a stub shipped as finished (paper).

**Changes:**

1. **One implementation per invariant, reused everywhere**: the universe rule, the funding order, the
   derived arrays, the report labels. A second implementation is a future bug.
2. **Accessor-level acceptance, not manifest-level**: every data product is accepted by calling the
   engine's own accessors on it (section 4.2), because shape and hash checks pass on mis-ordered data.
3. **Compute-then-judge ordering enforced**: any derived quantity (beta, breadth, net) is attached
   before any gate reads it, in every window, with a test asserting no gate ever sees a null derived
   value.
4. **No stubs**: a module whose docstring promises a capability must have a test that exercises it on
   synthetic data before it ships.

These restate sections 4.1-4.4 as the bug-avoidance principle: the way to spend time on research is to
make the surrounding system boring, tested, and reused.

## 3. Where the time went

Infrastructure, not research, dominated the edition. Approximate but counted from the record:

| Area | What it cost | Recurrence |
|---|---|---|
| Data extension to "now" | 5 distinct defects before one correct generation: manifest `parent` field, `traded`/`oi` arrays not extended, funding duplicated at the seam hour, funding sorted time-major (every lookup returned nothing), universe rebuilt by an ad-hoc volume rule instead of the edition's seasoned rule | every edition that extends data |
| Rebuild chain after any data change | calibration binds the exact data identity, so each data fix forced calibrate → kit → release, ~25 min each, four times in one evening | every data fix |
| Paper continuation | the inherited `paper.py` was a stub (`"simplified tick"`, `"placeholder"`); a working desk had to be written from nothing, then 6 failed cycles before the first pass | every edition that promotes to paper |
| Gates and beta lifecycle | beta attached after the gates were judged, so every fold failed on a null beta; six rounds (~8 h) discarded and the field restarted | once, but at full cost |
| Roster/plumbing | eleven distinct coupling failures at launch (namespaces, toolchain pin, service class, whitelists, missing prompt dirs, stale socket, open clock segment, stale session, duplicate supervisors) | every new edition |
| Fixture change mid-field | the 1% invalid-decision tolerance was declared after the field opened, so the field restarted | once |
| Extending the catch-up | the first two extended measurements were wrong (funding order, then universe rule) and had to be redone and re-published | twice |

The pattern is not "we were unlucky". It is that the edition's *surrounding system* — data lineage,
paper continuation, publication, roster plumbing — is rebuilt per edition and carries no tests,
while the engine underneath is mature and stable. Each new edition therefore rediscovers its own
plumbing defects on paid runs.

The single most expensive structural fact: **a defect found at the end invalidated numbers produced
at the start.** The universe rule was discovered after the catch-up had been measured, published and
reported. Any invariant that can invalidate past measurements must be tested before the first
measurement, not after.

## 4. Changes for V17

### 4.1 A conformance gate before any paid work

**What happened.** V16 discovered its couplings one at a time, at launch, with a live field.

**Change.** One command, `check-edition`, run on synthetic roots, that must pass before a field
opens or a paper desk activates:

1. one synthetic round end to end (lane, jail, stage map, measurement, feedback into round 2);
2. one paper cycle on a synthetic generation, including a seam-parity assertion;
3. one data append rehearsal: append a week, prove the parent is byte-identical and the accessors
   serve the new rows;
4. roster checks: every team has a scope, a configuration and an authorization for the exact release;
5. a report generator run over the release, so label bugs surface before publication.

**Acceptance.** The gate is green on the release being launched, and the same command is the first
thing V17 runs after any `src/` change.

### 4.2 Data appends must be accepted by the accessors, not by the manifest

**What happened.** A funding table in the wrong row order passed every hash and shape check and
served nothing; a universe built by a different rule passed every check and changed who was
tradable. Both were found late.

**Change.** An append is published only after it proves, on the sealed child:

- every pre-existing week of `membership` reproduces exactly under the edition's own
  `build_membership` rule and `UniverseRule` (V16's guard does this; make it universal);
- `membership(t0)` and `funding(t0, days, members)` return non-empty at three sample dates;
- every derived, time-indexed array is extended (`traded`, `oi`, `oi_value`) — derive them from one
  function instead of copying them;
- funding is ordered `(symbol, funding_time)`, deduplicated on `(symbol, hour)` at the seam;
- the parent generation verifies by hash after the child is written.

**Acceptance.** A one-week append to a synthetic store passes all five, and the same suite runs
against the real generation before every cycle.

### 4.3 Decouple the calibration binding from the data identity

**What happened.** Changing a single data generation forced a full recalibration, kit rebuild and
release rebuild — four times in one evening, ~100 minutes of compute for changes that did not touch
a single criterion.

**Change.** The calibration binds the *criteria and the data policy* (universe rule, windows,
maturity gap, cost views), not the generation id. A generation may be declared an **extension** of
the calibrated one when its prefix is byte-identical; only a change of rule or window forces a
recalibration. The release records both ids and the prefix hash that proves the inheritance.

**Acceptance.** Extending a generation by one week re-derives the release in minutes, with the
calibration binding unchanged and the prefix hash recorded.

### 4.4 Paper continuation belongs to the library, not to the edition

**What happened.** V16 shipped a `paper.py` whose two central functions said "simplified" and
"placeholder". A stub with a promising API is worse than no module: it looks finished.

**Change.**

- The continuation lives in one shared module across editions, with a test that runs a real cycle
  on a synthetic generation.
- The platform's own rule is the design: `run_coupled` refuses checkpoint continuation, so a cycle
  replays from the original freeze. That makes parity structural instead of hoped for.
- Every cycle publishes only after proving the seam: account checkpoint, hourly equity, weekly
  books and fills identical to the qualified report. A mismatch withholds the forward numbers.
- Forward evidence is labelled separately from historical evidence in every artifact and report.

**Acceptance.** A new edition gets a desk by naming a release and a team; no new continuation code.

### 4.5 Measurement semantics that stop meaningless rankings

**What happened.** A book showed Sharpe 2.68 on +0.2% return because its annualised volatility was
0.21% — an almost-cash book. The number was arithmetically right and analytically worthless.

**Change.** Every report prints annualised volatility and mean gross beside Sharpe, and a book
counts as *measured* only above a declared activity floor. Keep worst-day and drawdown gates: they
caught real risk (team-06's −5.65% day) that Sharpe alone hid.

**Acceptance.** No published table can show a Sharpe without the risk that produced it.

### 4.6 Use the model families as an experiment, not just as a roster

**What happened.** Twelve teams across three families produced four passing books, but nothing in
the edition ever compared the families. We cannot say whether DeepSeek, Qwen or GLM was better, or
whether the differences are distinguishable from noise.

**Change.** Record every team's family, rounds used, best gate-passing book and catch-up result in
one table; report the per-family distribution with the sample size. With four teams per family the
answer will often be "indistinguishable" — say so, but produce the table.

**Acceptance.** The V17 review contains a per-family table and an explicit statement of what the
sample can and cannot support.

### 4.7 One report generator, not one script per question

**What happened.** Phase labels were hardcoded to "holdout" and printed catch-up columns under the
wrong heading; a verdict table read a missing key and printed zeros; a stale summary reported three
false failures to a team.

**Change.** A single generator reads a release and emits every table the edition publishes, with
phase labels derived from the calendar rather than typed. Any ad-hoc analysis script must import it,
not re-implement it.

**Acceptance.** One code path produces the IS/holdout/catch-up table, the verdict table and the
paper status; changing a label is one edit.

## 5. What to keep

- Twelve teams, three rounds, 5,400 s of research clock; the "use the budget, do not merely spend
  some of it" rule ended early stopping.
- Blind lanes, fresh source, no leakage; round-end measurement feeding the next round.
- The 1% `maximum_invalid_decision_share` tolerance, declared and enforced everywhere: the absolute
  rule rejected a Sharpe 1.20 book on one 15.3% sizing slip in 155 weeks.
- A default template that proves the gates feasible before launch. In V16 it was market-neutral;
  under the section 2.1 risk budget it stays a valid feasibility proof, but neutrality is one
  admissible strategy, not the only one.
- Gates that fail loudly with named reasons, and the worst cost view as the deciding one.
- The end-of-edition adversarial review. In V16 it found the universe-rule defect that seam parity
  could not see — a paper desk that reproduced history perfectly while populating its forward weeks
  with the wrong universe.

## 6. Open items

- `holdout.require_inference` is true but no team runs the hosted mechanism test, so every holdout
  report carries reliability failures that say nothing about the edge. Either run it organizer-side
  for the finalists or set it false and state what is then unmeasured.
- Team-08-class books: certification rested on a control at the shipped default sizing because the
  team's own configuration drives the ablation template to hold nothing. Decide whether such a book
  is certifiable, and with which control.
- Delistings and listings are now handled for the four desks (contracts refresh, termination records,
  prospective admission with empty history), but `exits` stays empty because there is no announcement
  feed: every delisting uses the conservative no-notice path, not a known settlement price. A real
  notice feed is the V17 upgrade. Funding 503s are retried then recorded as gaps; watch that rate.
- The section 2.1 regime split and risk budget are the key new design risk: the crash-regime drawdown
  and worst-day gates must be calibrated on the actual crash windows, and the rally-capture fraction
  and beta ceiling must be frozen before the field, not tuned to make a favourite book pass.
- Closed hours can be revised upstream. Because a cycle replays from origin, a revision shifts the
  whole forward path; each cycle records its store id so the shift is traceable but not prevented.
- The V16 work is uncommitted in its worktree. V17 must not start from a dirty tree.

## 7. Launch checklist for V17

```
[ ] regime split (crash / rally / chop) frozen from the basket path before the field
[ ] risk budget (beta ceiling, net ceiling, rally-capture fraction) frozen; crash gates calibrated on crash windows
[ ] fast research feedback path measured in single-digit minutes; full measurement reserved for qualification
[ ] deterministic prefix cached with a seam check; research and paper replay only the increment
[ ] check-edition green on the release being launched
[ ] data append rehearsal passed on a synthetic store and on the real generation
[ ] calibration binding records the data policy, not the generation id
[ ] paper module tested on a synthetic generation, seam parity asserted
[ ] report generator produces every published table from the release alone, regime table included
[ ] roster: scope, configuration and authorization for every team
[ ] family table defined before the field opens
[ ] no src/ change after the field opens; if one is unavoidable, the field restarts and says so
```
## 3. V27 reflection: no winners, and how to make teams build generic models

Written at the close of V27 (release f69ab519). V27 fixed V16's design contradiction — the hard
neutrality caps were replaced by a regime split + a 0.5 risk budget, and a mandatory round-end
measurement guaranteed a scored book every round. The machinery worked: 30 rounds measured across 10
teams, 7 books cleared the development gates. **Yet no book generalized.** This section is the
evidence and the design answer, because the next edition must produce models that work in any regime,
not models that fit one window.

### 3.1 What the evidence shows

The forward decay is the whole story. Best gate-passing book per team, development -> holdout -> catch-up:

| team | dev Sharpe | holdout Sharpe / return | catch-up Sharpe / return |
|---|---|---|---|
| team-06 | 3.90 | +0.45 / +2.4% | -0.45 / -1.15% |
| team-07 | 3.34 | -0.49 / -3.6% | (not held out) |
| team-08 | 1.45 | +0.33 / +2.1% | +0.04 / +0.02% |
| team-01 | 1.35 | -0.21 / -1.7% | — |
| team-02 | 1.63 | -0.26 / -1.4% | — |
| team-03 | 1.50 | -0.41 / -2.9% | — |
| team-05 | 0.81 | -1.60 / -5.0% | — |

Five of seven went negative on the unseen holdout. The two that stayed positive (06, 08) failed the
holdout reliability gates: their +2% return came from two good quarters and two bad quarters, and the
field-adjusted t-test lower bound was negative (-0.030%/day, -0.032%/day) — statistically
indistinguishable from zero. By the catch-up, 06 had reversed to a loss and 08 was flat. **The
development edge decayed monotonically as it moved forward in time.** That is overfitting, not edge.

### 3.2 Root causes (each tied to the record)

1. **The field converged on one strategy family.** The shipped template is neutral cross-sectional
   momentum, and every team iterated on it: team-06 = 35-day trend minus a funding tilt, team-07 =
   longer-horizon trend plus slow funding reversal, team-01 = momentum overlays on a benchmark core.
   Seven "different" books were seven parameterizations of the same momentum+carry mechanism. When the
   holdout crashed, they all failed together. There was no diversity to be robust.

2. **Research optimized the visible window.** Teams were scored on development Sharpe, so they tuned
   lookback/tilt/vol-target to fit the development rally. team-07's round-3 note says it changed
   vol_target 0.07 -> 0.06 at round close specifically to clear a cost gate — that is curve-fitting to
   the gate, not economics. The holdout was an after-the-fact test, so nothing during research pushed
   back against overfitting.

3. **The crash was never experienced during research.** The regime split exists, but the research
   clock ran on development (a rally window). The teams never saw their book fail in a crash while they
   could still fix it. The regime gates judged them at the end, after the parameters were frozen.

4. **No certification.** Zero teams spent the optional engine run on the signal test, and the
   organizer pooled signal test was never run. So we cannot say whether any book had real alpha versus
   beta or luck. "Passing the account gates" was the only bar, and it is a survival bar, not an edge bar.

5. **The edge is too small to be reliable.** Even the best holdout book earned ~2% over a year with
   quarterly sign flips. A genuine all-weather edge must be larger and more consistent than that, or it
   is noise the gates correctly reject.

### 3.3 What to change to get generic models (V28 priorities)

In order of leverage:

1. **Make research walk-forward across regimes, not fit one window.** Split the research clock into
   chronological folds that each span crash/rally/chop, and give the team its book's per-regime feedback
   *during* research, while it can still change the book. A team must see its crash failure and repair
   it before the round closes. This converts the regime gate from a final judge into a training signal.

2. **Score generalization, reward it explicitly.** Rank books by their worst-regime and out-of-sample
   performance, not development Sharpe. Add a development->holdout decay penalty. The book that is
   mediocre everywhere but robust beats the book that is brilliant in one window and dead in the next.

3. **Force strategy-family diversity.** Ship several economically distinct templates (carry,
   mean-reversion, trend, volatility-risk-premium, neutral) and/or assign families to teams, so the
   field explores different mechanisms instead of seven momentum variants. Diversity is the only free
   lunch in a crash.

4. **Make the signal test mandatory for a winner.** A book cannot win unless the organizer's pooled
   signal test confirms an effect versus the benchmark that survives the field adjustment. Survival
   gates are necessary, not sufficient. This is the difference between "a book" and "a strategy."

5. **Constrain overfitting structurally.** Cap the tunable parameter count, require a registered
   economic prior and a confirming ablation before a parameter change is accepted, and penalize
   complexity. The ablation must show the mechanism pays, not just that the number went up.

6. **Score alpha versus the basket, per regime.** Report net-of-beta excess return in each regime, so a
   book is judged on what it adds over holding the market, not on absolute Sharpe that a rally inflates.

7. **Spend the clock on robustness, not tuning.** Rebalance the research budget: less time re-fitting
   development, more time on out-of-sample folds, doubled-cost runs, and the falsifier. The current
   hour is mostly spent tuning the visible window; that is exactly the behavior that produced decay.

### 3.4 The one-sentence lesson

V27 proved the machinery can measure generalization honestly; it also proved that **if you reward
development fit, teams will overfit development.** To get generic models, the next edition must reward
and *train* generalization during research — walk-forward regime feedback, diversity, a mandatory
signal test, and a worst-regime score — so the teams are pushed toward robustness while they can still
change, not judged on it after they have frozen.

## 4. V62 reflection: the gates work now — the models are the limit (2026-12-22)

V62 ran the seven V27 priorities: family assignment, mandatory signal test plumbing, B1 param cap
(live bite), per-regime alpha vs basket, robustness clock. Result: **first passing IS field of the
era** — 36/36 rounds measured honestly, 10/12 books above +0.9 best Sharpe, two qualified (carry,
regime-gated MR) — then **0/2 on the sealed 12-month holdout** (−1.03 / +0.14 Sh, betas ≈ 0,
annual excess −6.8% / −4.4%). The failure mode moved from gate unsatisfiability (V58/V61, 0/12 in
IS) to pure generalization collapse. That is the measurement working, not the tournament failing.

For V63, in priority order:
1. **Do not tune gates to rescue past failures** — the ladder is the only clean signal we have.
2. Put regime-shift exposure *inside* development: dev folds must contain flipped-drift states (or
   move to walk-forward folds), so mechanism consistency is trained, not just judged at reveal.
3. Surface regime coverage in IS feedback: tell each team which dev fold-states its book never
   earned from (rank-IC already ships; add the coverage note).
4. Ablate team-09 before designing: cleanest failure object (kept 0.14 unseen, failed only
   mechanism consistency) — the gate logic may be the transferable kernel.
5. Kit debt from this run (details: `top40-v62/private/field-closeout/CLOSEOUT.md`): auto-rebind
   calibration on identity drift; e2e tests through the field's real fork entrypoints; a synthetic
   PASS field that walks reveal→selection (the V61-era deep_dive bug only ran when books passed).
6. Check `burned_windows.json` before freezing: V62 consumed the 2025-07→2026-07 holdout for its
   books; V63 needs a plan for what sealed span remains.

## V63 SPINE — feedback geography and the extended sealed gate (agreed by the organizer, 2026-12-23)

Diagnosis that drives this: across V55–V62, organizer-run development feedback produced books tuned
to the yardstick, not the market — V62 proved dev rank ≈ uninformative about sealed performance
(dev +0.27 → unseen +3.20 best in field; the two formal IS passers scored −1.03 and +0.14 holdout).
V63 therefore moves the wall, not the goalposts.

### Geography (replaces the fixed division since v55; this is a deliberate, dated break)
- **Team-visible slice**: 2021-10-04 → WALL. The wall is a published date, never a secret; teams
  know exactly where their evidence ends and the test begins.
- **Wall (proposal, to freeze)**: 2023-06-30. Visible history ≈ 21 months, still spanning the 2021
  collapse, the 2022 Terra/FTT chain and the 2023 chop — three distinct regimes.
- **Primary sealed gate**: 2023-07-01 → 2025-06-30 (24 months). Reports: pooled Sharpe, per-regime
  alpha vs the basket, cost×1 and cost×2 as co-primaries. Length halves the SE vs a 12-month gate
  (≈1.0 → ≈0.7 annualized-Sharpe units) — still probabilistic; say so in every report.
- **Catchup confirmation**: 2025-07-01 → 2026-11-24 plus future hours appended additively. Ladder
  law unchanged: IS → gate → catchup → paper; no direct-to-paper; reveal-all stays organizer-only
  diagnostic and never feeds back to teams.
- These spans were organizer-opened in earlier editions; evidence class stays capped at
  retrospective_screening. Participant blindness is what the wall restores. Update
  `burned_windows.json` and `reuse_disclosure` at freeze.

### Feedback law (the core change)
1. Teams may receive organizer feedback ONLY on the visible slice: own-lane curve (deterministic,
   identical to their own runs — its real job is bug-catching), process verdicts, and a regime
   coverage note (which visible-slice states their book never earned from).
2. **No organizer-computed number on any bar at or after the wall reaches a team before the reveal**
   — not a score, rank, percentile, hint, or aggregate. The gate lies entirely in territory where no
   organizer feedback has ever been generated; that is what makes the 2-year extension pure.
3. Rounds stay 3 × 5400 s; they are blind-refit opportunities, not tuning against a disclosed metric.
4. Performance past the wall is 100% the teams' responsibility, stated verbatim in the kit: the
   organizer's yardstick exists only after your data ends; anything you cannot validate before the
   wall, you own.

### IS becomes a process/discipline gate (no dev-Sharpe ranking)
- Preflight, signal test on visible slice, cost/turnover/activity discipline: unchanged mechanics.
- Plateau/stability goes from advisory to BINDING: a parameter spike or crisis FAIL is a fail even
  with a beautiful visible-slice Sharpe (stress_lab already ships).
- Parameter cap ≤8 (B1 continues). Declared economic prior + falsifier in NOTES.md (continues).

### Pre-registered self-test (audit, not advice)
- Every bundle ships its own split inside the visible slice (train / validation / pseudo-holdout,
  dates declared) plus `self_test.py`; the organizer REPLAYS it deterministically.
- Honesty delta = claimed vs reproduced validation performance. Proposal to freeze: |delta| beyond
  tolerance → FAIL; moderate divergence → penalty in the reveal report. Generalization discipline
  becomes a graded deliverable, not a slogan.

### Pending at freeze (organizer's personal decisions)
- Exact wall date; honesty-delta severity (fail vs penalty vs both-tier); whether the visible slice
  keeps the 2021-10-04 origin; confirm gate/catchup boundaries against universe coverage of the
  sealed generation before pinning.
- Roster law unchanged: every team `auto`. Budget law unchanged. Shared data by reference unchanged.

### Costs accepted
- Cross-edition gate comparability breaks at V63: it becomes the new baseline for V64+.
- Expect a worse-looking field (no feedback loop to rescue broken books); read V63 as the clean
  baseline of what blind, self-audited research produces — that is the experiment.


## 5. V63 reflection: the yardstick is honest — three editions, zero survivors (2026-12-25)

V63 ran the wall geography exactly as the spine pre-registered. Evidence, from
`top40-v63/private/field-closeout/` (field.json + RANKING-FINAL.md + 36 lane feedbacks):

- **IS as process gate worked.** 36/36 measured, 16 passes, 10/12 books qualified; cost discipline
  was the binding IS failure (9/12 early rounds), teams visibly repaired across blind rounds
  (team-02 dev Sharpe 0.50 → 0.63 → 0.92-PASS; team-04 fail → fail → PASS). Zero feedback leaks:
  the wall law held for a full field. The honesty channel bit for real: team-06 claim-vs-replay
  delta 0.488 (fabrication), team-05 0.051 (borderline) — caught, flagged, never used to pre-judge.
- **The 104-week sealed gate produced 0/10.** Failure anatomy: 8/10 books failed raw holdout P&L;
  team-12 passed the full 24-month holdout clean (+1.50 / 2x +1.29) then died in catchup on
  sign-test 3/6 + account survival (underwater_duration, full_account_safety — 7–8/10 books failed
  those in the 2025H2–2026 tape); team-02 was the strongest unseen book in program history
  (+1.67/2x +1.54 holdout, +0.85/2x +0.70 catchup, dd ≤ 5.9%, |β| ≤ 0.09, integrity 0.002) and
  died **only** on the binding fold-cadence law in both sealed phases.
- **Dev rank is uninformative about unseen, confirmed on a second, blind field.** Deep-dive minimax
  #1 (team-04, dev +1.69) ranked mid-whoop at unseen −0.98; minimax #8 (team-02) was best unseen
  +2.51. V62's discovery was not an artifact of feedback tuning: blind research also cannot rank
  its way to the future with a 21-month yardstick.
- **Family signal emerged from blind convergence.** Twelve independent teams, assigned families:
  `neutral_relative_value` produced the two best unseen books (02: +2.51, 12: +1.04); trend/carry/
  regime-gated decayed past the wall. The families-as-experiment law (V17 §4.6) is finally paying.
- **Ensemble stage-2 is dead infrastructure.** Zero certified legs in two editions — the deflated
  signal test has no power on visible-slice sample sizes; the mechanism only ever refuses.

The through-line across V61/V62/V63: every gate that could be gamed was closed, and the result
converged to the same number — zero. The tournament now measures honestly; what it has measured,
three times, is that research under this clock (3 × 5400 s, 21-month visible slice) does not find
alpha that survives 24 unseen months at 2x costs. **The remaining limit is the research budget and
the visible history, not the yardstick.**

## 6. V64 SPINE — spend the clock, lengthen the history, pre-register a forward gate (2026-12-25)

Frozen first (do not tune to rescue past failures — V27 lesson, verbatim):
- Wall geography + feedback law (process-only IS, nothing past the wall reaches a team pre-reveal).
- Fold-cadence BINDING on sealed replays (team-02 is not rescued).
- Cost 2x as co-primary; honesty self-test as audit; sealed = one-shot opens, ledgered.
- Roster law: all teams `auto`. Data by reference; additive appends only.

Changed for V64, in priority order:
1. **Research clock: rounds 3 → 5** (same 5400 s/round law). V63 evidence shows the repair
   trajectory (r1→r3 improvement in nearly every qualified book) was truncated by the round cap,
   not by the budget law. Organizer authorized 2026-12-25.
2. **Visible history: origin 2021-10-04 → 2020-01-01**, wall slides to keep 104 sealed weeks;
   gated on a universe-coverage + burn check before freeze (§6.2). A 21-month yardstick cannot rank
   across regimes; a 42-month one contains 2022 collapse, 2023 chop, 2024 blow-off, 2025H1 crash.
3. **Forward-only ladder (organizer decision, 2026-12-25, verbatim: "do not leak any data, we
   must find generic models without cheating").** V63's sealed windows are burned
   (`burned_windows.json`): the organizer has seen what 2023-07→2026-11 does to books, so no
   promotion verdict may rest on them again. V64's ladder is **IS → forward gate**, nothing else:
   IS-qualified books run on data that does not exist yet, pre-registered window and length
   (≥104 weeks, boundaries frozen in the design before the field starts; clock of decision =
   window close, ~1 year after field end). The burned span may be replayed ONLY as organizer
   diagnostics explicitly labeled `retrospective_screening`, never as a ladder step, never fed
   to teams, never used to adjust any gate. Evidence class `forward` — unambiguous, unseen by
   teams AND organizer at freeze — is the only path to paper qualification. Accepted cost:
   slower verdicts, fewer concurrent editions; the program's output is generalization evidence.
3a. **Paper-desk non-cheating law (covers the running V62 team-05 + V63 team-02 desks).**
   Desks are frozen bundles and stay non-qualifying forever (their books were picked after a
   sealed reveal — the selection bias is disclosed, never laundered). Forward marks flow to the
   organizer evidence ledger only: never to any team, never into V64 design, criteria, family
   assignment, or gate thresholds before the V64 forward window closes. No parameter, weight or
   rule may be changed while any desk tape is visible; desk cycles that fail parity publish
   nothing. The desks' forward tape may inform a post-V64 research question; it may not touch
   the experiment.
4. **Continuous generalization score beside the binary law.** Pass/fail unchanged; the reveal
   reports per-book margin on every binding check (how far cadence missed, 2x-adjusted Sharpe
   net of hurdle, account-survival headroom). Zero-survivor editions then carry information:
   "02 died at 2/5 folds, 12 at 3/6 sign" is actionable next-edition evidence; a bare 0/10 is not.
   Never fed to teams pre-reveal — law unchanged.
5. **Retire ensemble stage-2** by explicit deprecation in the design (keep the code, remove the
   claim). Two editions of zero certified legs is the answer.
6. **Landmines codified, not memorized** (all bit V63 live): build tool runs `verify_kit`
   (done, 375fce99); CI test for calibration producer-source drift; grep-test for CPU/date
   literals in edition namespaces; **check-edition must exercise the full field grading path**
   end-to-end on a synthetic lane (V63's check-edition was GREEN while after_round crashed on
   first real measurement — the field-only code path is the one rehearsal that matters).
7. Fast-launch law stands (no canary chains; certify once; go).

### 6.2 Pre-freeze checks (blocking)
- Universe coverage for 2020-01-01 origin (Binance USD-M listings pre-2021-10 are thin; if
  coverage < 20 symbols at origin, fall back to 2021-01-01 and say so in the design notes).
- burned_windows audit for every new boundary; seal-ledger entries planned before any replay.

### 6.3 The one-sentence lesson
V63 proved the tournament can produce honest evidence; three zeros say the bottleneck is now the
research clock and the past — V64 buys time instead of moving goalposts: more rounds, longer
history, and the first gate made entirely of data nobody has seen yet.

## 7. V68 reflection: the first PROVEN verdict, and what the seal taught us (2026-12-30, revised after adversarial review)

V68 rendered the first verdict under the historical-seal law: proven under the frozen
rule — t 2.20 vs an empirical bootstrap line of 2.09, 5/12 joined, catchup Sharpe 1.51 —
and a live paper desk whose parity-or-refuse law is proven in production (seam drift
<1e-9, 5/5). The PROCESS is the demonstrated result. The review (independent subagent +
re-verification from cached sealed curves) corrected the record: the share rule is
uniq-Sharpe/vol (frozen code from V66, not accidental risk parity); the luck line is
already a correlation-aware block bootstrap (seed noise ±0.04); the verdict margin is
RULE-dependent (combined t 1.95 tilted / 1.63 naive 1/vol / 1.46 equal vs line 2.09 —
under the conservative weight set V68 reads "positive, not proven"); the honest forward
anchor is prequential (H1-fit → H2 Sharpe +0.43, not 1.38); the "visible metrics that
travel" table was noise-level (best +0.50 at p=0.10, n=12; visible-vs-sealed ρ=-0.17,
p≈0.6); and the stability/min-half story was anti-predictive (t08 worst catchup).
What survives every attack: the seal, the one-shot ledger, blind lanes, parity-or-refuse,
and the lifecycle-freeze law (183 retroactive terminations appeared after the seal, 40
pre-seam — the desk's parity check caught them). Full evidence and the revised plan:
`tournament/top40-v68/LESSONS-V69.md` (v2).

## 8. V69 SPINE — keep the seal, fix the epistemics around it (2026-12-30, revised)

Non-negotiable: sealed 2y holdout + sealed ≥25-week historical catchup, one-shot ledger,
blind teams, frozen criteria, paper only after verdict, sealed vs forward evidence
separate. Priorities (mechanisms in LESSONS-V69.md §3):

1. P1 rule-robustness law — PROVEN only if combined t beats the line under the most
   conservative of a frozen weight set {uniq/vol, 1/vol, equal}; ≥50k bootstrap
   tournaments, published MC error, and a program-level trial register in design.json.
2. P2 prequential disclosure — every verdict reports H1-fit→H2 Sharpe beside the
   descriptive number; the paper desk anchors decay on the prequential value.
3. P3 visible scoring as science — one simple frozen rule (era-min unique Sharpe), old
   score shadowed invisibly, ρ-vs-seal published post-verdict; if nothing predicts,
   shrink the visible game to a conformance screen.
4. P4 placebo null — reported per book, never a gate.
5. P5 diversity cap ρ≤0.6 on combined membership (pre-registered); family tags cut.
6. P6 capacity report at stated reference AUMs + funding-spike quarter; capacity never
   softens or rescues a verdict; binds nothing on a no-orders paper desk.
7. P7 seal→paper conversion KPI — per-member forward-vs-prequential pooled across
   editions, pre-registered downgrade rule ("not refuted" wording) at 0.3× by
   desk-month 12; never promote on a streak; basket-relative drawdown triggers.
8. P8 sealed-run preflight — dry-run the verdict codepath on visible windows before
   opening sealed budget; parallel parts; verdict clock ≤3h.
9. P9 lifecycle library law — frozen-past-weeks + lifecycle freeze as shared defaults;
   epoch-hash every lifecycle table into the sealed manifest at verdict time.
10. P10 random-control bench — K=40 synthetic no-skill books through the sealed pipeline
    per edition (V66 precedent), replacing the tuned-canary idea (rejected: it needs
    unbounded seal queries and carries false-veto risk).
11. P11 regime throttle only as a free shadow column of the existing desk cycle.
12. P12 clock/hygiene — ≤3 rounds, stage cleanup at verdict, verdict copies in git,
    design lint before paid work.

New laws from the review: **do not spend a seal twice** (V69 rules motivated by V68
sealed outcomes are labelled pre-registered hypotheses, frozen before V69's field,
never asserted as design), and **seals age** (advance the tape; no window renders more
than one rule-set verdict). Rejected on evidence: min-half weights; fitted visible-score
features justified by 12-point correlations; tuned canary with veto authority;
publishing seal-derived rationale to blind teams; forward-calendar gates (standing).
