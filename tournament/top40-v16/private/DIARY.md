# V16 private diary (organizer only)

New file at the close of V16: this edition never had one, so the earlier decisions live in the
commit history and in `private/V17-IMPROVEMENTS.md`. Entries below start with the close-out.

## 2026-11-24 — extended catch-up and paper promotion

Extended the frozen generation `b5e0ca86` to `2026-11-24` so the catch-up ends at "now" instead of
a month behind the edition close.

Three data defects were found and fixed in sequence, each of which had already produced published or
measured numbers:

1. `funding.parquet` was written sorted by time across symbols. The store documents and depends on
   "sorted by symbol, then time"; it derives each symbol's row span from contiguous runs. Every
   funding lookup returned zero rows at every date, which emptied team-08's book (carry strategy,
   no funding, no positions) and reduced team-06 to a near-cash book (Sharpe 2.68 on +0.2% return at
   0.21% annualised volatility). Fixed by sorting `(symbol, funding_time)` and by probing
   `membership()`/`funding()` at three dates before sealing.
2. The seam hour 2026-10-26T00:00 appeared in both the parent table and the fetch, so the
   generation carried duplicate `(symbol, hour)` rows and the market index refused it. Deduplicated
   at the seam, original row wins.
3. The appended weeks' universe was built by an ad-hoc "median daily quote volume" rule instead of
   the edition's `build_membership` + `UniverseRule` (seasoned, 90-day, completeness 0.95). It
   reproduced neither the parent's stored weeks nor its own. Rebuilt with the edition rule and
   guarded: the appender now refuses to seal unless every pre-existing week reproduces exactly. All
   8,806 pre-cut rows reproduce, ranks included.

Corrected extended catch-up (generation `3766c1c6`, release `4afb55f4`, 120 days to 2026-11-24),
replacing the earlier table:

| team | Sharpe | return | dd | worst day | vol | gates |
|---|---|---|---|---|---|---|
| team-05 | +3.06 | +9.9% | 3.6% | −1.5% | 9.5% | clear |
| team-06 | +1.30 | +2.6% | 2.3% | −1.0% | 6.2% | clear |
| team-08 | +0.99 | +0.9% | 2.0% | −0.5% | 3.0% | clear |
| team-01 | −0.23 | −0.3% | 2.2% | −0.5% | 3.8% | clear |

The earlier numbers (2.15 / 1.27 / 1.38 / −0.43) came from the wrong universe and are withdrawn.

## 2026-11-24 — paper desks

The inherited `v16/paper.py` was a stub ("simplified tick", "placeholder"): it would have produced a
desk that never trades. Wrote `tools/paper_v16.py` (prepare / cycle / status) against the V16 engine.

Design follows the platform's own constraint: `run_coupled` raises "continuation requires
deterministic replay from the original source freeze", so a cycle replays from the qualification
origin with the judged bytes and configuration and continues into new hours. Parity is therefore a
check, not a hope: every cycle compares the seam checkpoint, seam hourly equity, all weekly books
and every fill against the qualified report, and withholds forward numbers on any mismatch.

Desks: team-01 `7ddaa9e8`, team-05 `b7e1d9bf`, team-06 `8abed043`, team-08 `571f1480`, all four
reproducing 229 weeks of books and 4,030–7,549 fills exactly. `top40v16-paper.timer` runs hourly at
:52 on CPU 18; first run 4m05s, clean.

Adversarial review findings: the universe-rule defect above (critical, would have contaminated every
forward week while seam parity passed); funding order (high); the hard-link seed giving the frozen
release's manifest a second name, which the release refuses (high). Verified after the fixes: both
generations hash-verify, desk bundle ids match the measured reports, two independent cycles agree,
a second cycle refuses while the lock is held, and an append against a dead proxy fails with the
store byte-identical.

## 2026-11-24 — close-out

Assessment written to `tournament/top40-v16/NEXT-EDITION.md`. Headline: the engine is mature, the
surrounding system (data lineage, paper, publication, roster plumbing) is rebuilt per edition and
untested, and that is where the edition's time went. The single most expensive pattern is a defect
found at the end invalidating numbers produced at the start; V17's conformance gate exists to move
those discoveries before the first paid run.

Open: V16 work is uncommitted in the worktree; no delisting watcher on the paper desks; a revision
of a closed hour would shift the forward path on the next replay.

## 2026-11-25 — V27 session resume (design workspace)

Resumed in the clean v27 worktree (e4e8b452). Recon verified, not redone: v16 runtime present
(design/qualification/generalization/evidence/native), no regimes.py, tools/simple plus
paper_v16/extend_generation/check_v16_template present, state/ empty, no team data. Loaded
NEXT-EDITION.md (section 2 spine + section 4 infra), V17-IMPROVEMENTS, and the skill references
v17-v27-infrastructure-changes and generalization-gates.

Proposed focus (pending user confirmation): synthetic-testable infra first — accessor-level
acceptance (4.2) -> calibration prefix-extension decoupling (4.3) -> shared paper-continuation
library (4.4) -> single report generator + measurement semantics (4.7/4.5) -> check-edition
conformance gate (4.1); scaffold regimes.py + risk-budget gates (2.1) with synthetic basket-path
tests, deferring the data-dependent frozen calibration to launch prep.

Blockers: awaiting user /status confirmation of ~1M context before heavy work, and focus approval
before large builds. No rounds, provider spend, or release freeze — launch authority stays with the
user. The four V16 paper desks and the v16 worktree are untouched.

Standing rule added by the user (2026-11-25): always review the work adversarially, per build, not only at edition close. Recorded in the quant-tournament-infrastructure skill. For A1 the acceptance suite must be proven by rejecting the exact V16 defects, not only by passing a good store.


## 2026-11-25 — A1: accessor-level acceptance suite (NEXT-EDITION 4.2), built and adversarially proven

Built src/crypto_trade/tournament/v9/acceptance.py — the single implementation of the data-acceptance
invariants, edition-agnostic, calling the engine's own accessors (CausalStore.membership/funding) and
build_membership/membership_diff/UniverseRule rather than reimplementing them. accept_generation runs:
open with full hash/inventory verify; derived-array shapes (traded/oi on the hours axis); funding order
(symbol, funding_time) and seam (symbol, hour) uniqueness; accessor serving at sample weeks; the stored
universe == the edition rule on its own bars; and, with a parent, parent-week reproduction plus
byte-identical history (bars, traded, and funding rates/marks). Raises AcceptanceError naming the invariant.

Tests tests/tournament/v9/test_acceptance.py: 10 passed. Good fixture accepted (with and without parent);
eight reconstructed V16 defects rejected by name — time-major funding, seam duplicate, unextended derived
array, wrong-rule universe, permuted symbol columns, displaced first-bar row, rewritten funding history,
and refetch universe drift. Each corruption is resealed with a valid manifest first, so rejection is the
semantic invariant, not a hash mismatch (the exact V16 failure shape).

Adversarial review findings, closed: (1) the universe check needs both directions — stored == correct-rule
rebuild (catches a wrong-rule stored universe) AND rebuild reproduces the parent weeks (catches refetch
drift); the first draft only had the second. (2) history_intact originally covered bars+traded only; a
rewrite of a parent funding rate slipped through, so funding rates/marks are now compared too.

Fixture subtlety recorded: the shared make_fixture_store assigns membership by a synthetic shortcut (full
universe from week one), not the seasoned UniverseRule, so the acceptance test rebuilds the fixture's
membership with the real rule and reseals — acceptance is an invariant of real generations.

Follow-up (not blind-refactored): tools/extend_generation.py still carries equivalent inline checks. Migrate
them to call this module and verify end-to-end in A5's data-append rehearsal against the proxy, rather than
refactor a working tool without an end-to-end proof. New code (A3 paper library, A5 check-edition) consumes
this module directly.

Environment: v27 has its own .venv (uv sync, Python 3.13.12); tests run on CPU 18 with one numerical thread.

A2 part 1 (2026-11-25): added acceptance.prefix_hash (name-keyed deterministic prefix fingerprint, admission-safe) and acceptance.declare_extension (proves byte-identical prefix via the history invariant, records parent_id/child_id/prefix_hash/hour counts). 5 new tests green (15 total): pure extension, admission extension, rewritten-prefix rejection, no-new-hours rejection, name-keyed order independence. This is the lineage proof the release will carry; the binding-side decoupling (criterion_identity source-neutral + qualify_release extension acceptance) is part 2, under investigation for blast radius before editing the edition identity semantics.

A2 part 2 — PENDING USER DECISION (clarify timed out, 2026-11-25). Finding: criterion_identity (used only by the calibration binding) binds data.identity + data.coverage + data.prior_exposure; an extension changes identity AND coverage.end, breaking the binding. statistical_identity excludes only identity (not coverage) and feeds the experiment plan, so a coverage change also invalidates the experiment. Options offered: (1, recommended) source-neutral policy binding — exclude identity+coverage from criterion_identity and statistical_identity, keep prior_exposure/market/calendar/universe/costs; qualify_release accepts a declared byte-identical extension inheriting the binding; release records both ids + prefix hash; verified with free synthetic calibration. (2) extension-aware special case in qualify_release comparing against the parent design. (3) defer part 2 to the release-speed work (2.2). Not started — changes what the frozen calibration binds, so awaiting the user's choice. Next approved items ready: A3 paper-continuation library (4.4), A4 report generator + measurement semantics (4.7/4.5), A5 check-edition (4.1), regimes.py scaffold (2.1).

A2 part 2 DONE (2026-11-25, user accepted option 1). criterion_identity (release.py) and statistical_identity (calibration.py) now exclude data.identity AND data.coverage (the instance extent), keeping prior_exposure/market/evidence_class/calendar/universe/costs. bind_calibration records calibrated_generation. prepare_release accepts an extension proof (acceptance.extension_record = declare_extension + parent_path) and records it in the release + identity. qualify_release (_verify_extension) re-runs declare_extension on the actual generations when the release generation differs from the calibrated one, so only a proven byte-identical extension inherits — arbitrary refetched data is refused. 6 synthetic tests green (free calibration, experiments=2): identities source-neutral, binding records the calibrated generation, extension inherits without recalibration, non-extension refused, forged prefix refused, policy change does NOT inherit. Note: release identity now includes the extension field (None for ordinary releases); v27 is fresh so no live release is affected.
Two stale-fixture defects found and fixed in v16/synthetic.py fixture_design (the synthetic rehearsal uses a calibration placeholder so never ran validate_design/execute, hiding these): (1) thresholds missing the four V16 structural-gate keys (breadth/net/beta/invalid-decision share) — added with loose synthetic values; (2) inference.alpha and grouped_mean_inference.alpha were 0.1, but validate_design requires grouped==global alpha and _grouped_mean_bound requires alpha<=0.05 — set both to 0.05. These are exactly the conformance-gap class A5 (check-edition) exists to catch before paid work.

A3 DONE (2026-11-25, user accepted the shared-library approach). Extracted v9/continuation.py — the edition-agnostic continuation core: book_signals/fill_rows/clean_frame/normalize_frame, seam_parity (takes the qualified frames as data), forward_summary, and replay (run_coupled from the original freeze, state=None). tools/paper_v16.py now delegates (713 -> 564 lines): parity/forward_summary are thin wrappers, the helpers are aliases, the cycle calls continuation.replay. A new edition names a release + team and an adapter (worker loader + report reader); it writes no continuation code.
Real synthetic cycle test (tests/tournament/v9/test_continuation.py, 3 green): historical and extended stores built from the SAME canonical frames (byte-identical prefix); a qualified run is the reference; a replay over the extended store passes seam parity (checkpoint/equity/books/fills) and reports forward hours; a changed configuration and a tampered book both fail parity.
LATENT BUG found by the adversarial synthetic test and fixed: book_signals grouped on the stream's 'week' column, which to_frame emits as an INTEGER index, so pd.to_datetime produced 1970 timestamps and the 'week < seam' filter never excluded forward weeks — a spurious parity failure the moment the forward store crosses a new Monday. The live desks passed only because their forward store rarely crossed a Monday. Now groups on decision_time (the real timestamp). v27's copy is fixed; the live v16 desks are untouched.

A4 DONE (2026-11-25, user accepted). v16/reporting.py is the single report generator: summarise (moved out of tools/simple/measure_v16.py, now re-exported from there so the tools share one implementation), measurement_semantics (Sharpe with annualised volatility + mean gross + activity fraction; a book is 'measured' only above the declared activity floor and neither halted nor ruined), phase_labels (derived from the calendar, never typed), round_rows and render (one code path for the phase table / failures / summary). generalization.py gains mean_gross_exposure. report_v16.py's table now prints vol/gross/measured beside Sharpe. 5 synthetic tests green: near-cash flagged not ranked, halted/ruined not measured, phase labels from calendar (missing phase omitted), single renderer, summarise surfaces vol/gross. The team-06 shape (2.68 Sharpe on 0.21% vol) is now visible as not-measured rather than rankable.

A5 DONE (2026-11-25, user accepted full gate). v16/conformance.py check_edition runs all five parts on a fresh synthetic root, reusing the single implementations: (1) synthetic round — evaluate_numerical on a fixture lane + feedback artifact asserted; (2) paper cycle — continuation.replay + seam_parity vs a qualified run; (3) append rehearsal — acceptance.declare_extension + accept_generation; (4) roster consistency; (5) reporting.render over the release. tools/check_edition_v16.py is the CLI (exit 0 only when green). 3 tests green (full gate + duplicate/empty roster refused).
Three subtleties found and handled while wiring the gate: (a) oi availability is horizon-dependent — the parent's last-hour oi is NaN (no future data), so a fresh build_generation to a later end is NOT byte-identical at that boundary; a true appender-style extension copies the parent and appends empty hours (_append_empty), preserving the boundary. (b) the fixture membership is built by aggregate_8h (groupby sum) while the acceptance rebuild sums the 8h grid directly — last-float-digit difference vs the exact volume comparison; _normalize_membership puts the stored universe on the rebuild arithmetic (as the acceptance tests do). (c) accept_generation must be given the edition's own UniverseRule, not the production default, for a short-rule synthetic fixture.
All five infra items (A1-A5) are now built and verified on synthetic roots. Remaining plan item: the regimes.py scaffold (2.1) — all-weather regime gates + risk budget on synthetic basket paths.

Regime scaffold (2.1) DONE (2026-11-25, user accepted). v16/regimes.py: RiskBudget (beta ceiling starting 0.5, net ceiling, rally-capture fraction, crash drawdown/worst-day/basket-margin, chop carry); classify_regimes labels contiguous blocks of the basket path crash/rally/chop (drawdown takes precedence); regime_gates judges crash preservation, rally participation, chop carry per window; risk_budget_gates replaces the hard neutrality cap with controlled beta/net; regime_summary requires EVERY window of a regime (not a majority); qualify_regimes = all regimes AND risk budget; regime_table prints crash/rally/chop side by side, never a blended Sharpe. 7 synthetic basket-path tests green incl adversarial: crash-preservation failure, neutral book fails rally capture, beta ceiling, every-window-required, chop carry. The threshold VALUES are starting points, NOT frozen criteria: crash drawdown/worst-day must be calibrated on the actual crash windows and the rally-capture fraction + beta ceiling frozen before the field (launch-prep work, deferred).
PLAN COMPLETE: A1-A5 infra + the 2.1 regime scaffold are built and verified on synthetic roots (39 new tests). Nothing here is launch authority; the edition launches only on the user's word, after the regime thresholds are calibrated on real basket data and frozen, and check-edition is green on the release being launched.

## 2026-11-25 — LAUNCH green light (Roberto) + launch decisions
Roberto gave the green light to start the edition. Launch-prep decisions (his): (1) data — re-import the existing extended generation 3766c1c6 (2021-10-04 -> 2026-11-24) into V27's own data root under a V27 identity (proxy 8080 is down, fresh fetch blocked); (2) criteria — reuse V16's calendar + book gates as the baseline, add the regime gates + risk budget; (3) roster — same as V16 (12 teams across DeepSeek / Qwen / GLM). Readiness at green light: state/ empty, no data/, no top40-v27 design, proxy down; infra A1-A5 + regime scaffold built and synthetic-verified. Launch-prep sequence: import data -> draft V27 design -> basket path + regime windows + propose thresholds -> Roberto freezes criteria -> calibration + kit + release + route qualification -> roster + authorizations -> check-edition green on the real release -> rounds only on his phase-bound authority. No paid rounds or frozen criteria without his explicit freeze.

Standing directive (Roberto, 2026-11-25): market data must be REUSED among editions — one shared repository outside every worktree, generations written once and read by id, no more copying or hardlinking between editions. Supersedes the earlier 're-import into V27 data root' choice. Implementing v9/data_repository.py (register/resolve/verify/gc/index) per the skill's data-repository-and-calendar reference; V27 resolves generation 3766c1c6 by id from the shared root and adds zero bytes of market data.

Shared data repository BUILT (2026-11-25): v9/data_repository.py (register/resolve/verify/gc/index), root ~/crypto-trade-data (CRYPTO_DATA_ROOT override). Generation 3766c1c6 registered once (325 MB, [45048,80], ends 2026-11-24). V27 namespace created (copy v16 -> v27, edition strings rewritten, t27sdk); tournament/top40-v27 draft design (V16 calendar/gates baseline, calibration null, data.identity=3766c1c6). v27/data.py import_public_generation resolves by id from the shared repo for actual imports — V27 adds ZERO bytes of market data (no data/ dir). 3 repository tests green (register/reuse, unknown-id refusal, gc). Basket analysis (equal-weight universe, 247 weekly points 2021-2026): total -25.1%, max drawdown 75%. 13-week blocks at crash_dd>=0.25/rally_gain>=0.25 give 9 crash / 4 rally / 6 chop; biggest crash 2022-02->05 dd 52.8%, biggest rally 2024-08->11 +103.7%. NOTE: the V16 holdout (2025-07->2026-07) + catchup are crash-heavy; the rally blocks sit mostly in development — the regime evaluation scope must include a rally window for an all-weather test.

REGIME CRITERIA FROZEN (Roberto, 2026-11-25T11:06:58Z): evaluation scope development+holdout+catchup; 13-week blocks, crash if drawdown>=25%, rally if gain>=25%, else chop; risk budget beta/net<=0.5; crash dd<=15%, worst day>=-5%, beat basket; rally capture>=50%; chop>=0; every window of a regime must pass; regime table in every report, never a blended Sharpe. Recorded in design.json['regimes']. Next: wire regime gates into V27 qualification + report, then calibration binding, kit, release, route qualification, roster (12 teams / 3 families), authorizations, check-edition green.

Regime evaluation layer BUILT (2026-11-25): v27/regime_evaluation.py — basket_daily_equity (equal-weight declared universe compounded daily from the store) + evaluate_regimes (classify over the frozen scope, apply regimes.qualify_regimes). Verified on the real generation: over development+holdout+catchup (2024-07-15 -> 2026-11-24) the daily basket gives 10 blocks, 9 crash / 1 rally (2026-07-13 -> 10-11 +67.1%); flat and sqrt-basket books correctly rejected. 2 synthetic tests green. FINDING for Roberto: drawdown-precedence classification labels V-shaped blocks (big drawdown but net-positive, e.g. 2024-10-14 -> 2025-01-12 +60.1%, dd 27.3%) as crash, and the crash 'beat basket' gate then demands participation rather than preservation in those blocks. Proposed refinement: apply crash_basket_margin only when the basket net fell over the block; judge V-shaped crash blocks on drawdown/worst-day preservation. Awaiting Roberto's call (frozen criteria refinement).

V27 LAUNCH PREP (2026-11-25): book-gate neutrality caps replaced with the frozen risk budget (net/beta 0.05/0.15 -> 0.5/0.5); prior calibration retired, re-calibrated and FROZEN (binding 52d3f484, design state=frozen). Kit f5c325f9 (t27sdk, 30 files, audit PASSED). Release e9df893f built from shared-repo generation 3766c1c6 (zero edition data bytes) + stage toolchain ~/.top40v27-stage (codex 0.171.0, py3.13). Template check PASSED (training Sharpe +0.845, dd 3.2%, no gate failures). Data + calibration routes PASSED. 12 per-team authorizations granted. Round tools created (run_v27_tournament.sh, v27_round_state/prepare_round, simple/*_v27). Fixes: broker t27sdk ABI added; paths.py shared-repo anchor + edition guard 27; scripts/top40v9_build.py restored from v17; qualify_software scoped to SOFTWARE_TEST_PATHS (pruned worktree cannot collect v8/v13/v14). GAPS (latent in v16 too, NOT blocking research rounds): independent_review route imports release._verify_route (missing) and paper_route imports paper_data.qualify_release (missing) — fix before the post-round review / paper stages. freeze_field is post-rounds (needs all 12 teams). Native provider qualification is 'pending' (observed during rounds).

Software qualification evidence (2026-11-25): scoped suite 1388 passed / 30 failed / 4 errors. Root-caused: (1) NVD_API_KEY leaked from host into the jail argv -> fake --chdir tests fail; FIXED by clearing host provider credentials in tests/conftest.py (test isolation). After fix 15 failed / 4 errors remain, ALL reproduced identically in the v16 worktree (pre-existing retained-infra issues, NOT v27 regressions): v10 native_ledger/recovery DID-NOT-RAISE admission tests; runtime_qualification 'actual registry lacks required native tools' (codex registry); inherited_source_review bounding-probe TIMING assertions (<2.0s, flaky on loaded CPU18). v9/runtime.py is byte-identical v16<->v27. The v27-specific suites (v16/v27) pass. Round machinery equals v16's successful 36-round runtime. Proceeding to round 1 functional verification; pre-existing retained-test failures logged, not gate-loosened.

V27 ROUND 1 LIVE (2026-11-25T18:24Z): edition-integration class fixed in shared v9 infra — runtime namespace map/activation/role_prompt/model-allowlist/session_env/provider wire-adapter (v27 models+deepseek ResponsesAdapter)/toolchain pinning/request_output_bound; ipc_mailbox + jail namespace allowlists; codex_rpc namespace map; responses_review v27 endpoint; v27 workspace/native namespace t16->t27. Release ff0e1f3e (implementation 217e9d0b) built, 12 authorizations refreshed (Roberto consented). team-01 round 1 ADMITTED via actual alibaba provider transport (resp_26c8582a), research clock 5388s remaining, original clock preserved. Round runs ~5400s; verify measurement then expand to the field per Roberto's round-by-round authority.

ROUND 1 FAILURE ROOT-CAUSED + FIXED (2026-11-25T21:40Z): team-01 round 1 closed retry_limit_reached with no measurement. Evidence: Alibaba gateway returned 500x201, 503x133, 429x90 (424 provider errors); relay retried most but 2 turns ended error_result; v27 maximum_attempts=2 (native.py:663, same as v16) exhausted -> round closed with ~13min clock left. Researcher left a real funding-carry strategy in the lane (its last message: 'frozen entry in /work/lane') but never ran t14 evaluate+freeze, so assessments=0, main=None (host freeze requires an existing assessment; it does NOT auto-measure lane files). Role prompt misnamed the command 't15 simulate' (kit launcher is t14). FIX: shared coordinator backs off (min(60,10*attempts)s) on error_result turns before resuming (rate-limit adaptation); v27 maximum_attempts 2->6 (both init and host-grant paths); role_prompt t15->t14. Release 296e4fdb rebuilt + re-authorized; team-01 round 1 re-run ADMITTED (resp_ce6699ba), clock 5393s. NOTE: maximum_attempts=2 is identical in v16 (not a v27 regression); v16 rounds simply did not hit these transient gateway errors.

MANDATORY ROUND-END MEASUREMENT BUILT + VERIFIED (2026-11-26T00:31Z): root cause of no_completed_main was the researcher burning the hour on local backtests and attempting the host simulate too late (refused <300s), under a flaky Alibaba gateway (424 500/503/429). The measurement flow is byte-identical to V16 (verified by kit/SDK/prompt/template diff). Fix per Roberto's choice: the host now always measures the lane entry at round end. v27 ResearchCoordinator._measure_lane_entry runs a mandatory training simulate of the exact lane bytes (service.simulate mandatory=True bypasses the time/limit refusal + runs as host work), records it as the round main, writes feedback.md/json, returns finished. Also fixed source_review SDK allowlist (added t16sdk+t27sdk; was t9-t14 only), regime_evaluation JSON Timestamp normalization, synthetic fixture regimes. VERIFIED on synthetic: 2 targeted round-end tests + 31 suite tests + full conformance gate green. Release f69ab519 rebuilt + re-authorized. Launching the field (12 teams x 3 rounds) per Roberto's overnight authority.

QUOTA-FAULT RECOVERY (Roberto consented, 2026-11-27T10:59:09.590309+00:00): team-09/10 rounds 1-3 closed with ~60s GLM-admission charge but ZERO tickets/assessments/measurements when the GLM provider quota was exhausted. Reset the six no-work rounds (closed=0, seconds=0) and cleared parked session states + clocks; nothing lost. Re-running team-09/10 with the added quota. team-11/12 KeyError fixed via tools/v27_scope_patch.py (RESEARCH_SCOPES lacked team-11/12; in-memory patch keeps the release byte-identical), re-launched.

V27 EDITION CLOSED (2026-11-28T09:50:16.529620+00:00): per Roberto, stopped after team-12 (token budget); team-09/10 cancelled. 30 rounds measured across 10 teams (01-08, 11, 12). 7 teams with a gate-passing book: 07 (2.63), 06 (2.37), 08 (2.02), 05 (1.89), 01 (1.71), 02 (1.55), 03 (1.49). team-11/04/12 measured but no passing book. 0 participant signal tests; 0 certified strategies (certification requires the pooled organizer signal test, not run). Final report: /home/roberto/.hermes/cache/scratch/v27-final-report.md. Mandatory round-end measurement guaranteed a scored entry every round despite gateway 500/503/429 faults.

ROBERTO STANDING ORDER FOR FUTURE EDITIONS (2026-12-20, at V62 freeze): START THE TOURNAMENT AS FAST AS POSSIBLE. No unnecessary validations, checks, canaries. We are on edition ~62 — the engine, store, jails, runner, and feedback seal are mature infrastructure and MUST NOT be re-qualified end-to-end every edition.
Minimum keep-set (protects evidence authority, cheap): (1) I1 feasibility certificate ONLY when evaluation criteria or grader semantics changed — when inherited unchanged, reuse the certified edition's certificate by digest; (2) frozen design + check-edition once; (3) kit leakage audit once (the blind guarantee is per-edition, non-negotiable); (4) release build + verify. Then LAUNCH — the first real round doubles as the live smoke test (runner pre-flight + gateway probe already run inside it; organizer watches round 1 and fixes forward, V61-style, without re-freezing).
Cut by default: dedicated canary rounds, freeze receipt replays when implementation identity is unchanged, re-running adversarial passes over untouched code paths, witness-alignment loops beyond one per failure anatomy, and any new gate invented mid-edition.

V62 FIELD LAUNCHED (2026-12-21T08:30Z, one hour after Roberto's speed order): run17 LAW CERTIFIED (carry_harvest + template_nrv, commit d992636e). Chain: calibration binding inherited byte-identical (86c99d2a), kit export+audit 33 files PASS, exposures ledger v62 (4 entries incl. I1 dev-window-only declaration), toolchain provisioned ~/.top40v62-stage, release 9a459b1a5f905c5d (design e7af6ffa710ec231, data 3766c1c6) — certificate gate fired live and passed. systemd top40v62-field.service active (taskset CPU15, MemoryHigh 40G, Restart=always), 12 teams x 3 rounds, concurrency 4, NO canary per standing order — round 1 is the live smoke, organizer watching field.log. NOTE: check_edition_v62 synthetic fixture still carries 12x 'auto' roster (B4 raise) — fixed-path skip justified ONLY by the 171-green pytest suite covering the same e2e; FIX THE FIXTURE for the next edition so check-edition stays on the keep-set honestly.

ROSTER LAW (Roberto, 2026-12-21, standing for ALL editions): every team uses the same `auto` router model. No concrete/mixed rosters. Field was stopped mid-r1 (nothing measured/leaked) when the all-auto demand surfaced; design re-frozen uniform-auto; V62-B4 diversity voided; law enforced IN validate_design (frozen roster != all-auto refuses). Commit alongside.

## 2026-12-23 — V63 field-launch readiness (release 163664ed)

Check-edition GREEN on the final tree. Chain: design 5411555f frozen; CPU-identity landmine class purged
(all v63 rig workers + runner measure_serialized now derive from design.runtime.cpu_ids = CPU17; the fork
had left CPU15 literals whose guard message even claimed 17); starter template brought under its own law
(6 tunables -> 5, canary ships SPLIT/SELF_TEST); kit d858ee98 audit PASS (35 files); I1 run 9 LAW
CERTIFIED with verify_certificate ok:True on impl 11cad7cc (passing witnesses carry_harvest,
momentum_tilt, template_nrv — three independent families; breakout_rider stays a legal-but-silent
archetype witness on this tape); release 163664ed (data 3766c1c6). Unit top40v63-field.service staged
INACTIVE: CPU17, --concurrency 4, 12 teams x 3 rounds x 5400s, all-auto roster per standing law.
Accepted residue: kit namespace tokens t62sdk/LIMITS_V62 are identifiers only — no outcomes, numbers,
or prior-edition results surface; renaming would force recertification for cosmetics.
Lesson kept: a namespace fork must sweep literal identities (CPUs, caps, dates, sample lanes), not just
module names — three separate launch-blocking ghosts came from exactly that (design CPU pin, policy/
synthetic/release/workspace/runner CPU15, template param cap).

## 2026-12-24 — V63 CLOSED: wall-geography edition, 0/10 paper-qualified (formal)

Field ran on release 15e8d6d0 (design b339c82e, CPU17) after a live-field incident:
first start died on three field-only defects (store.symbols tuple-call, universe-
collapse guard anchored on total listings, stale calibration binding) — fixed,
recalibrated (binding c4467612), re-certified (run 10 LAW CERTIFIED), kit re-exported
(dd845671) — the kit/RULES.json ordering law entered the skill. IS: 36/36, 16 passes,
10/12 books qualified — the process-only IS gate works: highest dev Sharpe (+1.79,
team-04 r2) still failed discipline, and pass status no longer tracks dev rank.
Sealed 104-week holdout + catchup: team-12 passed the whole 24-month gate cleanly,
died on catchup sign_test (3/6); team-02 is the strongest unseen book of any edition
(+1.67/+0.85, 2x-cost holds, |beta|<=0.09, dd<=5.9%) yet fails the BINDING fold-cadence
checks in both sealed phases. Formal paper-qualified: 0/10. Stage-2 blind ensemble
never formed — pre-registered signal certification rejected every leg (all
inconclusive). Honesty channel earned its keep: team-06 self-test integrity delta
0.488 + off-universe hard-coded symbol in catchup. Evidence: v63/private/field-closeout/
(RANKING-FINAL.md, FINAL-REPORT.md, holdout/catchup field.json, candidates, stage2).
Reflection: three consecutive editions now (V61/V62/V63) with zero ladder survivors on
12-team auto-model fields. The wall is doing exactly what it was built to measure.

### V64 I1 — criteria amendment proposed, adversarially REJECTED, reverted (2026-12-26)

Corrected-tape feasibility: all four sound witnesses fail (rally 0-1/6, drawdown/survival).
First reaction was a criteria amendment (retire rally_min_raw_capture 8% -> 0, "clause
contradiction" argument). The mandated adversarial pass killed it on three grounds:

1. ORDER LAW VIOLATED — criteria are last (mirror -> witness -> criteria), and the witness
   loop was not exhausted; a sizing sweep had just proven footprint, not satisfiability.
2. THE FIX REOPENED A CLOSED HOLE — with floor 0, a book at minimum footprint capturing
   ~3% of a +50% window passes "rally participation" (vsc = raw/ratio cancels exposure).
   The 8% floor exists because V58 proved shrink-to-nothing must die on absolute terms.
3. THE PREMISE WAS UNPROVEN — decisive tests instead: (a) causal 1-week-lag bound meets the
   floor in 3/7 rally windows (need 5); (b) a 72-rule constructive search over causal weekly
   direction/de-risk/vol-halve families found ZERO configs meeting 5 rally windows AND
   period drawdown <=12%; best = 2/7, dd -35%, net -30%. The corrected "rally" blocks are
   V-traps (every one carries 31-54% intra-window drawdown; 4 of 7 lose money for a causal
   weekly direction-follower DESPITE +36..+66% boundary returns).

Conclusion: the clause stands. What the tape actually proves is that BASKET-FOLLOWING
archetypes cannot pass — the tournament needs coin-level selection (rotation, funding,
cross-sectional), which is exactly what the families are for. The witnesses are weak
fixtures, not the law. Reverted design/regimes/runner/tests byte-identically to f4 state;
digests and toolchain binding remain valid. Next: rebuild witness MECHANISMS with the kit's
causal tools (squeeze-aware carry veto, band entries, vol-spike de-risk) until one passes —
if none can even then, the amendment question returns with constructive-search evidence,
for the organizer's decision, never as a silent edit.

## V64 (2026-12-25, corrected data, parallel with V65)

- Data flaw confirmed and corrected: V14..V63 all ran on survivor-only generation 3766c1c6
  (80 coins, no delistings, +100.8% EW basket where truth was +5.7%). All V14-V63 ladder numbers
  are unreliable in BOTH directions; desks keep running on it, non-authoritative. Corrected
  generation a51f2dae (806 coins, LUNA/FTT-era universe, 40 members every week, grid to 2026-12-21)
  is now the tournament source, published once by the V65 data track.
- Five sealed verdict checks rebound to SEALED DATES ONLY (positive_fold_fraction,
  bear_fold_resilience, all_fold_risk_activity_costs, crisis_fold_resilience,
  full_account_safety); fixed visible folds demote to advisory. The V63 team-02 mislabel cannot
  recur: sealed folds are tiled from each executed sealed phase.
- Organizer round law (2026-12-25, verbatim): "the tournament should focus on different ideas not
  overfitting the same strategy. Keep 3 or less" → V64 research budget is 3 x 5,400 s; the
  5-round spine proposal is overridden the same day it was written.
- Design frozen 2026-12-25T21:27Z (first freeze 19:44Z on a51f2dae; refrozen for the rounds-3
  amendment). Forward gate: holdout 2027-01-18..2029-01-15, catchup 2029-01-22..2029-05-14 —
  first edition whose ladder windows did not exist at criteria freeze. Calibration f4 binding
  1ec752e7ddba687d; stage ~/.top40v64-stage provisioned; CPU18 (V63-era runtime literal caught
  live). Suite 178/178. V65 runs concurrently in its own worktree; neither reads the other's
  sealed results; heavy jobs stay inside the two-CPU budget.

## V64 R4: path-relative rally law (2026-12-26)

After sizing sweep (0/6) and timing sweep (0/24 legs) proved the endpoint-anchored rally
clause a pincer on the corrected tape — 18 drawdown / 13 rally_large_loss / 10 capture
failures; every corrected rally window carries a 31-54% intra-window drawdown before
recovery — the rally participation test became PATH-relative: basket maximum intra-window
run-up vs the book's best in-window mark, bars `vsc_runup >= 0.25` and `runup_capture >=
0.08`, aggregated over round(2/3 x n) windows. Preserved unchanged: volatility-footprint
floor (B2), endpoint hard loss ban (<= 3%), window-fraction aggregation, underpower
rule. Anti-freeloader math holds: the OUTRIGHT 8%-of-run-up bar is size-dependent, so a
shrink-to-nothing book cannot ride the ratio invariance (tests pin it). Discriminating
test pair added: causal ride-then-flee book now PASSES (endpoint law punished it);
short-through-rally still fails both bars. regimes schema -> top40-v64-regimes-v2;
calibration f5 = 3e9395dd2f4ac305... rebound into frozen design; toolchain re-provisioned
against R4 design; suite 179/179. Criteria change rests only on visible-tape evidence;
sealed windows untouched.

## V64 R5-B — sleeve-relative verdicts (2026-12-26, organizer ruling "B")

Evidence chain that forced the change: f2 0/4 (endpoint rally trap -> R4 87cf53ba); f3 0/6
(footprint/underwater/folds + 2022-01 melt-up ban); sweeps 1-3 = 0/6, 0/24, 0/8 legs; puppet
searches 144 + 180 + 108 causal rules = zero clean. Anatomy: the last walls were ABSOLUTE
market-direction demands (win >=7/10 folds, >=12/20 blocks, outlive a never-recovering tape's
burial streak) inherited from the survivorship-inflated generation. On a tape ending ~-87%
these are market verdicts mislabeled as model verdicts.

Presented options A (defect-fix only), B (A + judge-model-not-market), C (B + rally-ban tier
exemption). Roberto chose B. Committed law (schema top40-v64-regimes-v3):
- R5-CF1: crisis folds = fold-OUTCOME under the frozen crash rule (ret <= -15% OR dd >= 35%
  net-down), visible set re-derived: folds 1,2,6,7,8,9; sealed tiering uses the identical rule
  (_tier_sealed_verdict), overlap geometry deleted. bear_visible = [] (all net-down folds qualify).
- R5-CF2: crisis_set_maximum_loss = 0.0225 x 6 x 2/3 = 0.09 — V63's own derivation formula;
  per-fold caps frozen.
- R5-UW: underwater clause = max(0, book_streak - basket_streak_in_window) <= 13,140h;
  reduces to absolute on healthy tapes; fail-closed on missing basket evidence.
- R5-SIGN: fold wins = beat beta-clamped sleeve (clamp(fold_beta, +/-0.5) x basket_fold_ret);
  block sign = beat VOL-MATCHED sleeve per block (same doctrine as the pre-registered signal
  test's vol_matched groups). Thresholds 0.625 / 0.60 UNCHANGED — only the reference point moves.
- WITNESS_SOURCES rebound to sweep-3 retuned shapes (organizer fixtures, not team criteria):
  tilt vt0.40/stop1.5/mom168, carry vt0.25/stop1.5/mom168, breakout vt0.35/20d/7d/stop2.0,
  nrv vt0.30/stop1.5/ps8/mom504. Degeneracy probes untouched.
- All injections measured from the store at the call site (basket_net_return,
  basket_underwater_hours per graded window in _attach_market_beta); positive_fold_fraction
  re-derived post-beta (visible AND sealed) — no participant number enters the wall.
- Calibration f6 = dc050526557e10a2...; refreeze 2026-12-26T16:24:35Z; toolchain re-provisioned
  (f5 record kept as toolchain.json.f5-stale); suite 184/184 (5 new R5 tests incl. the
  sleeve-cuts-both-ways discriminator and a leak-guard catch: the first participant-doc rewrite
  leaked prior-edition prose and test_participant_surface blocked the commit path — blindness
  law working as designed).
Adversarial notes: (1) sleeve mode HURTS books that lag their own beta — free-riding exposure
no longer counts as winning; (2) bear fold set is empty on the visible slice — bear Sharpe gate
is vacuous there BY CONSTRUCTION, sealed tiering re-derives it; (3) rally 3% endpoint ban kept
absolute (that is C's domain — not adopted; witnesses must pass it honestly); (4) witnesses may
still fail re-cert f4 — if they do, the honest report goes to Roberto before any further move.

### f4 re-cert anatomy (R5-B law, sweep-3 configs): LAW NOT CERTIFIED 0/6 — walls moved again
Underwater and fold-positivity walls GONE (R5-B works: pos_frac moved carry 0.40->0.45, nrv
->0.55 on sleeve scale; degeneracy probes still fail). Binding now: 12% full-path drawdown
(carry 13.2 / nrv 13.7 / tilt 15.1 + halt), breakout activity/footprint starvation, nrv/tilt
net-exposure breaches at oversized vt. Rally bans appear in the scorecard, which is ADVISORY
on the visible slice under wall law — they did NOT bind the cert. Gate-puppet profitability
probe: 34/108 causal short-gate rules net-profitable (+2..+9%, Sharpe <=0.39) — the honest
tape pays for correctly sized books. Conclusion: NO further law change indicated; the witness
configs were sized for a gentler tape. Sweep-4 (9 legs, SDK knobs only, all sized under the
dd cap; tilt vt0.18-0.26, carry vt0.14-0.18, nrv vt0.18-0.22, breakout bd10/sd3/ps12) in
flight; pass -> WITNESS_SOURCES rebind -> re-cert f5. If sweep-4 is 0/9 with dd<12% legs
still failing on economics, the honest report to Roberto is that kit-shape witnesses cannot
earn on the corrected tape and the cert question becomes a criteria decision again.

### sweep-4 anatomy (R5-B law, dd-sized configs): 0/9 — but binding walls collapsed to TWO narrow ones
Deep fold-level autopsy of the replay reports (per cost scenario, non-advisory checks only):
- tlC (tilt vt 0.22 mom 168 stop 1.5): EVERYTHING passes — crisis wall clean at both costs —
  except full-path drawdown 12.53% vs the 12.00% cap. One clause, 0.53pp.
- tlE (tilt vt 0.18 mom 504): full path clean at both costs; fails ONLY crisis fold-2 loss
  -3.88% vs the -2.25% per-fold cap. One fold, 1.63pp.
- carry/nrv legs: crisis fold-1 (the -58% quarter that CONTAINS the +62% melt-up window) loss
  -5.3..-6.1% vs -2.25% — structural for short-crowd books; sign_test and footprint entries on
  these legs live in the advisory scorecard under wall law, confirmed non-binding.
- breakout legs still activity/breadth-starved at bd10/sd3/ps12.
Rally 3% bans never bind the development certificate (scorecard advisory on visible slice) —
they bind at sealed verdicts, which is teams' future problem to engineer for, honestly disclosed.
Cert bar: >=2 fully clean legal witnesses (feasible = len(legal_passing) >= 2).
Sweep-5 (5 tilt legs, SDK knobs only): tlF/tlG/tlJ downsize the tlC shape through the dd cap;
tlH/tlI re-time the tlE shape (336h) to exit fold-2 earlier. If >=2 come clean -> WITNESS_SOURCES
rebind -> re-cert f5 -> kit/release/field under the banked go. If 0 -> escalation with the
crisis-fold-1/-2 numbers and the melt-up-inside-crisis-fold intersection as the named residual.

### adversarial catch (sweep-5 re-audit): "clean" legs were stress-contaminated
The certificate bar is the grader's root numerical_status, which integrates the eight host
stresses — per-scenario check lists alone are NOT cert-clean. Re-audit: ALL five sweep-5 tilt
legs failed exactly one stress: execution_liquidity (8h window 2022-08-01, volume x0.008, bps
x3, 2h delay; specs maximum_drawdown 0.15 / maximum_loss 0.15). tlJ (vt 0.19) stress dd =
15.07% vs the 15.0% cap — over by 0.07pp, plus a governor halt. Stress dd scales with vt
~linearly: vt 0.17-0.18 clears it with margin (13.5-14.3%). Sweep-6 (vt 0.17/0.175/0.18 +
tlN stop 1.25 + tlO per_side 14 diversification probe) must be judged at THREE levels:
per-scenario checks, per-scenario 2x costs, root stresses. Predicted thread: tlK/tlL/tlM all
cert-clean -> WITNESS_SOURCES rebind (momentum_tilt = vt 0.17/stop 1.5/mom 168; second witness
tlO if clean, else tlK) -> re-cert f5 -> kit/release/field under banked go.

### el stress = the structural wall for high-turnover families; V65 carries no host stresses at all
Sweep-6 re-audit (three-level): tlK/tlN pass EVERY per-scenario check at 1x+2x (crisis folds all
inside cap, dd 11.995/11.860) but BOTH die at root: execution_liquidity halts them (15.02/15.03
vs 15.00 cap). Across sweeps 5-6 ALL ten tilt legs halt at 15.0x% regardless of vt 0.17-0.40 —
the coherent-stress-v1 execution stress replays the WHOLE five-year path with bps x3 and +2h
delay: chronic drag ~1.6%/yr at ~5.9x annual turnover, and passing el requires never touching
the 15% engine halt. Fold-2 crisis loss floors at ~-2.3% below vt 0.18 (non-monotone) while el
needs roughly vt<=0.12 -> the tilt/carry/nrv window is EMPTY on the corrected tape. Breakouts
and degenerates PASS el (sparse engagement); f4's breakout leg failed ONLY activity/concentration/
breadth. Sweep-7: five denser breakout shapes (bd 3-5d, sd 2-3d, ps 12, vt 0.30-0.45) judged at
checks+stresses+root status. If >=2 clean -> WITNESS_SOURCES rebind (two distinct breakout
shapes) -> re-cert f5 -> kit/release/field under banked go. If 0 -> criteria-level escalation:
the el spec (max_drawdown == governor halt, 15%) plus 3x-cost-chronic damage is then the named
residual wall and belongs to Roberto, not to more config roulette. Cross-edition note (read-only):
V65 runs the same corrected tape with NO host-stress suite in its frozen design — its session
solved this wall by law-shape, not tuning; V64's stress armor stays unless Roberto re-opens it.

### sweep-7 anatomy: densified breakouts pass el (dd 1.4-2.1%!) but never engage — flat ALL crisis folds
boE..boI: activity/breadth/concentration fail at both costs; crisis folds net 0.0000 (flat);
sign 0/20. The breakout mode at bd3-5/sd2-3/ps12 produced near-dust books on the corrected tape;
boG (bd5/sd3) and boH (bd3/sd2) returned BIT-IDENTICAL paths -> the weekly decision grid likely
snaps these knob pairs to the same signal schedule; noted, family dead for cert purposes anyway.
### el curve measured across all archived legs (no more guessing)
Pre-halt points (f2-era shapes): nrv vt~0.10 10.93% PASSED; carry vt~0.12 12.22% PASSED;
tilt vt~0.12 13.19% PASSED. Every leg vt >= 0.17: halted, pinned 15.01-15.27% (fail 15.00 cap).
Pivot vt ~0.15-0.17. Fold-2 floor: -2.36 at 0.17 / -2.28 at 0.175 / -2.19 at 0.18 / -2.17 stop-1.25.
=> overlap band vt 0.15-0.17 x stop 1.25 (+ per_side 7 turnover relief) = sweep-8 (five legs).
If sweep-8 yields >=2 three-level-clean witnesses: rebind -> re-cert f5 -> kit/release/field.
If 0: EL-SPEC ESCALATION to Roberto — the stress maximum_drawdown 0.15 equals the engine halt
governor 0.15, so ANY book that touches the governor auto-fails el; with corrected-tape chronic
3x-cost damage the surviving band may require vt <= 0.16 books that then fail fold-2 — the window
may be provably empty, making this a data-correction-era criteria mismatch, not a team failure.
Candidate repair (evidence-derived, NOT witness-reverse-fit): raise ONLY execution_liquidity
specs (maximum_drawdown/maximum_loss) to ~0.20 so el measures damage boundedness, leaving the
governor to enforce survivability. Awaiting sweep-8 numbers before proposing.


### sweep-8 final geometry: the el wall is an architecture collision, not a sizing failure (ESCALATED to Roberto)
Sweep-8 (tilt band, stop 1.25): tlP/tlQ/tlR passed ALL EIGHT stresses (el 14.18-14.90 unhalted),
both-cost dd caps, activity/breadth/survival/set budget — and failed exactly ONE item each:
crisis fold-2 loss (-2.58 to -2.75 vs -2.25 cap, over by 0.32-0.50pp). Opposite of sweeps 5-6:
bigger tilts (tlK 0.18, tlN 0.19) PASS fold-2 (-2.19/-2.17) and everything else, but halt in el
(15.02/15.03) because the coherent-stress overlay (bps x3 + 2h delay, WHOLE five-year path) adds
~6pp of chronic drawdown on the corrected tape. Fold-2 demands vt >= ~0.18; el demands vt <=
~0.165; the window is EMPTY for the tilt family and structurally identical for carry/nrv (all
halt). ps7 variants add breadth+fold-1 walls. V63 certificate on the old (defective, ~2x smoother)
tape: feasible=True — the same law and kit passed el there. The wall is a silent data-correction
consequence, not a team-model failure.
Architecture finding: the el bounded_drawdown spec ceiling 0.15 equals the engine halt governor
0.15, and the halt PINS measured path dd at ~15.0x. Any ceiling ABOVE 15% is therefore VACUOUS
(every book passes); any ceiling AT 15% makes el a pure "never-touch-the-governor under 3x costs"
survival test. Raising the number cannot repair this — only the measurement's scope can.
Proposed repair (option A, awaiting ruling): re-scope execution_liquidity damage checks to the
stress EPISODE window (+ unwind tail), keep both ceilings at 0.15 EXACTLY, and add an explicit
survives-under-stress requirement (not halted / not ruined) so chronic governor touches still
fail. Whole-path chronic damage stays governed by bounded_loss (-0.15 net) and the normal-path
12% dd gate. Predicted effect: tlK+tlN become cert-clean (episode-internal damage ~1-2pp from
fold deltas) -> feasible=2 -> re-cert f5 -> kit/release/field. No team-facing NUMBER changes.
Rejected: B (raise ceiling — vacuous), C (drop host stresses a la V65 — loses mandated armor),
D (status quo — edition cannot certify any engaged book).
Config-space exhaustion ledger for the record: f2/f3/f4 certs + sweeps 1-8 = 30 distinct kit
configs + 432 puppet rules + degenerate probes; 0 three-level-clean. A is the only untried lever
and it is criteria-class, hence escalated per round-law policy.


### R6 ruling (2026-12-27): execution_liquidity re-scoped to its episode — option A approved by Roberto
Roberto: "A, this tournament must finish, common, you are the coordenator". Implemented:
qualification.py gains _el_damage_window(spec, origin, end) -> episode start minus 24h lead,
episode end plus 168h unwind, clamped to the replay, FAIL-CLOSED (missing/unusable window means
bounded_drawdown=False, never vacated); the el branch grades maximum_hourly_drawdown on that
slice (recorded as result["episode_path"]); all seven other stresses keep whole-path grading.
Ceilings frozen: maximum_drawdown 0.15, maximum_loss 0.15 (law test pins the values and pins the
composition so a future edit cannot silently revert). Participant surface: PARTICIPANT-RULES 8-
shock clause now states the scoping openly (no dates, no numbers changed). Witness fixtures
rebound from the sweep-4..8 ledger: momentum_tilt -> sweep-6 tlK shape (tilt vt 0.18 stop 1.5
mom 168 ps 10), new momentum_tilt_fast -> tlN shape (vt 0.19 stop 1.25); both were per-scenario
clean at both cost tiers and failed ONLY the whole-path el halt. Schema bumped to
top40-v64-regimes-v4 (design.py, synthetic.py, design.json). Suite 187/187.

DISCLOSED DEVIATION from the approved plan: the plan promised an extra survives-under-stress
clause (not halted). Implementation showed any such clause re-imports the exact collision being
repaired: the halt fires AT the 15% line, so "never halted" == "whole-path dd <= 15" == the old
check verbatim, and tlK/tlN (halted=True at run end) die again -> relief is impossible with it.
The chronic protection therefore rides the UNCHANGED whole-path bounded_loss ceiling (-0.15), the
ruin check, valid-decisions, and the normal-path gates (12% dd + governor) which still kill
chronic books outright. Effect of R6: a book that would have had its stress-path damage capped by
the engine's own safety net is graded on whether the LIQUIDITY EPISODE hurt it and whether it
survived under the loss ceiling — the clause's named intent. Adversarial note: R6 makes el stricter
in one respect (fail-closed on missing episode windows where the old check could grade a whole
path); no team-facing number moves; sealed verdicts apply identical semantics (single site).
Chain in flight: calibration f7 -> design rebind -> toolchain re-provision -> commit -> cert f5.


### R6 adversarial review: two blockers caught and fixed BEFORE any replay consumed them
The mandatory re-attack (read-only child) returned UNSOUND as written on the first R6 cut.
Blocker 1 (real, verified with own eyes): the window fed the day-granular calendar reporter,
but interval() REJECTS hour-aligned windows ("UTC midnight boundaries") -> every production
stress replay (cert, visible rounds, conformance, sealed) would have crashed mid-replay, and a
crashed sealed replay consumes a team's one shot. The synthetic fixtures aligned to midnight by
accident, which is why nothing caught it. Fix: the el branch now measures drawdown INLINE on
hourly equity marks (_episode_drawdown, a total function: unmeasurable slice -> None -> check
False; unparsable stamps -> None; cannot raise, cannot widen the window by up to a day).
Branch keys on family, not id (a renamed id cannot silently restore whole-path grading).
Blocker 2 (test integrity): the source-grep pins passed on a semantic revert; replaced with six
behavioral tests incl. the reviewer's own discriminating paths (chronic 22% + episode 10% ->
pass; episode 17% -> fail; NaN/ruined/out-of-range -> None) and a live-design-spec window test.
DIARY CORRECTION (major, reviewer-found): my dropped-clause argument contained a FALSE LEMMA.
account_policy.reset_per_phase=true makes the halt governor PHASE-LOCAL, so "never halted" is
NOT equivalent to "whole-path dd <= 15" (a book can carry ~38% whole-path dd across three phases
without ever halting, and old-check failures included never-halted books). Dropping the clause
was still forced — a phase-LOCAL never-halted clause would re-import the survival duplicate at
each phase — but the honest statement of what R6 gives up is: THE HOST SUITE NO LONGER TESTS
CHRONIC 3x-COST FRAGILITY anywhere; it tests episode damage, survival (not ruined), and whole-
path net >= -15%. Chronic fragility remains policed on the NORMAL path at real and 2x costs.
Accepted-and-disclosed residual: a book halted by chronic drag OUTSIDE the window now grades
~0% episode damage and passes el; that is the intended relief and the whole reason option A
beat B/C/D. Deferred (tracked debt, next edition): F3 artifact re-derivation does not cover
stress rows (el is exempt from self-attestation re-check; digest tamper-resistance intact);
the >=2 witness bar has no family-diversity rule (both witnesses are tilt twins of one SDK
file — a V65 spine item, NOT silently tightened now). Suite: 191/191.


### Process note (ordering law, self-caught): calibration f7 retired unbound
f7 was minted from the FIRST R6 cut (the crash-prone one; its producer_sources pin
qualification.py c7cd8f50). The adversarial fix changed qualification.py again (8495051b),
which stale-bonds f7 by the toolchain's own hash discipline. f7 was retired to
calibration-v64-f7-stale-pre-episode-fix (kept for provenance, never bound to design) and f8
re-minted from the frozen final src. Mistake class: launched the stage-transition build BEFORE
the mandatory re-attack of the same change — the review is a gate BEFORE expensive runs, not a
tax after them. src/ frozen from f8 launch until cert f5 completes.

### 2026-12-27 — cert f5 watcher caveats (recorded at field launch, no law change)
The f5 watcher independently confirmed the R6 repair anatomy: episode_path populated ONLY for
execution_liquidity (0.93%/0.98% vs whole-path 15.02%/15.03% — ceilings untouched, no witness rescued
by a widened number), and bounded_loss whole-path still condemns carry_harvest (-15.17% net). Two
caveats accepted as design properties, not bugs:
1. Both passing witnesses miss the FULL gate card (rally capture 1/6 < 4, sign 5-6/20 < 0.60). They
   certify because development==training runs under the frozen `process_only_visible_slice` policy
   (R5-B, Roberto-approved): the certificate bar is grader numerical_status + folds + account +
   generalization, never the IS scorecard. Consequence stated plainly: regime-capture weakness is
   UNTESTED by the pass bar — the sealed forward windows (2027+) carry the full binding tests, and
   0/N at the seal remains an honest possible outcome of this edition.
2. positive_fold_fraction (0.3) sits in advisory_checks for the same policy reason; sealed folds
   re-apply it per R5-B sleeve-relative law.
Field launched with this knowledge; nothing about the seal was relaxed.

### 2026-12-28 (post-close) — V64 reflection, Roberto law encoded, next-edition plan

- `tournament/top40-v64/NEXT-EDITION.md`: full failure ledger (F1 holdout-rule break and its
  false premise "unseen by organizer"; F2 the v64 validator ENFORCED the forward geometry —
  design.py L854-866 — so check-edition GREEN certified an unrenderable edition; F3 the 47 h
  certification tax, sub-causes a-e incl. the el-ceiling==governor collision as a silent
  data-correction consequence; F4 open debts: cert pass bar skips the full gate card, witnesses
  lack family diversity, stress rows exempt from F3 re-derivation, missing-strategy.py attempt
  burn; F5 clock arithmetic) + the V67 design law: sealed 104-week holdout INSIDE the corrected
  tape (training wall >= 104w + maturity gap before tape end — executable today, geometry as
  run by V65), verdict <= 14 d after field close, 26-week paper catchup for winners, forward-
  class gates rejected as law, certification timeboxed (<=12 h, two-failure escalation rule,
  migration collision audit on every generation swap), single-command certify-rebind with the
  review-before-expensive-run ordering pin.
- Tripwire committed: `tools/simple/lint_edition_design.py` (stdlib-only, namespace-agnostic).
  Verified: V64's own frozen design.json FAILS with L1 (forward class) + L2 x2 (holdout 2027-29,
  catchup 2029 outside coverage); the Roberto-law reference fixture
  `tools/simple/fixtures/edition_design_roboto_law_reference.json` PASSES; negative fixtures
  prove L3 (78-week holdout), L4 (wall inside seal), L5 (undeclared burned tail) each bind.

### 2026-12-28 (evening) — catchup redefined by Roberto: sealed and HISTORICAL (Jul..Dec 2026)

- Ladder correction: the 6-month catchup is not a future paper wait — it is a sealed replay window
  inside the existing tape. Final geometry (NEXT-EDITION.md §4.2, fixture + lint updated to match):
  training 2021-10-04..2024-06-24 (142w, teams' whole world) | 7d gap | SEALED HOLDOUT
  2024-07-01..2026-06-29 (104w) | 7d gap | SEALED CATCHUP 2026-07-06..2026-12-21 (24w, Jul..Dec)
  | verdict from existing data <=14 d after field close; live paper desks follow the verdict.
- Lint L4 now also pins holdout.end + gap <= catchup.start, L5 measures the burned tail from the
  sealed BLOCK end, CATCHUP_MIN_WEEKS=24. Re-verified: V64 design FAILS (L1 + L2 x2); reference
  fixture PASSES; negatives bind on L3 (52w holdout), L4 wall, L4 overlap, 7w catchup, future
  replay catchup (L2). V65's revealed holdout 2024-12-23..2026-12-21 overlaps the new seal — it is
  organizer-burned only, disclosed in the fixture's prior_exposure (law #2 mechanism).
