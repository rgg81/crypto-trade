# Top 40 V9 research and evaluation design

The next edition will spend less time searching and require stronger evidence before naming a winner. Research has one short, metered round. Every team separates training from chronological development validation. Frozen entries face a separate sealed evaluation, followed by a recent catch-up check. Drawdown, net profitability and trading costs determine eligibility before a return-to-drawdown score determines placement. Zero teams may qualify.

The defaults below are concrete proposals for the resource budget and risk mandate. They are not thresholds fitted to a previous tournament, validated improvements, or a guarantee of future generalization. They must be frozen before observing new evaluation performance. See [policy-proposal.json](policy-proposal.json) for the same numerical defaults.

## Faster research with a fixed experiment budget

| Item | Proposed default |
|---|---:|
| Teams | 8 |
| Concurrent teams | 2 on the two authorized CPUs |
| Research rounds | 1 |
| Active research and engineering time | 60 minutes per team, shared across both roles |
| Evaluated configurations | 12 per team, at most 96 across the field |
| Aggregate model input and output token budget | 1,000,000 per team |
| Frozen finalists | At most 4 |
| Prospective paper candidates | At most 2, subject to qualification |

Eight one-hour team slots at concurrency two imply four hours of scheduled research capacity. Data preparation, official evaluations, inference outages and the final review add elapsed time; four hours is not a promised end-to-end duration. Reserve the data and runtime checks before starting paid team sessions. Reuse a frozen kit and cached results when their identities match. Run one bounded final adversarial review, with new checks only for concrete findings.

Compute the development path continuously and derive its four fold reports by slicing recorded outcomes, rather than repeating the entire path for each fold. Keep causal fitting and any declared block-boundary refits intact. Run lightweight source and validity checks on every trial, then the complete integrity suite once for each final frozen source. A cached integrity result is reusable only for identical source, policy, runtime and data identities. Do not repeat model inference for bookkeeping or status polling.

Count every input token, including cached input, and every output token against the conservative resource ceiling. Reasoning tokens already included in output usage are not counted twice. Before a model request, reserve a conservative input-token bound, including cached input, plus its maximum permitted output; limit or refuse a request that would exceed the remaining ceiling. Requests with unknown usage require reconciliation before another request. Retries consume the same token and active-time ledgers; failed processes cannot reset them. A bounded retry policy and outage accounting must not silently expand the budget. Model configuration retains the required Sol model and explicit max reasoning; that setting does not waive the time or usage limits. Pin the exact CLI and runtime before activation.

The narrowly authorized host continuation exception is specified in [RESOURCE_EPOCH.md](RESOURCE_EPOCH.md). It retains the entire unknown reservation inside the original ceiling, preserves original time and experiment history, and requires independent one-use authority after verified process closure. All other unknown-usage requests remain parked.

Allocate the twelve experiments as one simple baseline, at most five main candidate versions, four preregistered robustness variants and two ablations. Teams retain the full shared research hour. Freeze the chosen main candidate before the host runs the four robustness variants and two ablations automatically, outside that hour. Do not replace it with the best neighbor. No additional optimization round follows final frozen-source validation or holdout feedback. Ordinary metered development feedback belongs to the single research round and its twelve-ticket ceiling.

A configuration includes source, parameters, feature and training choices, fitting schedule and random seed. A grid of ten configurations spends ten tickets even when submitted in one batch. The fixed chronological folds and cost scenarios inside one ticket are evaluation procedures, not extra choices. A behavior-changing bug fix spends a ticket; an exact replay of the same configuration and inputs uses the cached result. Runtime mechanics can be checked on synthetic data without a market-performance ticket. An experiment is spent once any market-performance result is exposed, even if its author calls it debugging.

A preregistered ablation may exactly reproduce the completed baseline. After the chosen main is frozen, use that original cached result and retain its baseline ticket, result and producer identity. The two ordered ablation references record this use; it grants no additional candidate or diagnostic choice. Other reuse across diagnostic categories remains refused.

The host meters evaluation feedback and witnesses hashes; teams cannot reset counters or run private PnL searches outside that path. Log attempted configurations, including failures and discarded trials. This caps measured experiments, not unobservable ideas or all implicit model-selection decisions. Causal coefficient refits specified in one frozen algorithm are not new configurations; hidden hyperparameter sweeps are.

## Data windows and who can see them

Use consecutive Monday-aligned windows. Week counts are authoritative; month and year descriptions are approximate. Choose calendar boundaries using declared freshness and recency rules before reading performance. Never slide a window to improve a score.

| Window | Default duration | Purpose and access |
|---|---:|---|
| Feature warm-up | Up to 52 weeks before research | Backward-looking feature initialization, unscored; the maximum required history must be declared |
| Initial training | 104 weeks, about 24 months | Team research, feature development and causal model fitting |
| Development validation | 52 weeks, about 12 months | Four chronological 13-week blocks; metered feedback to teams |
| Total research span | 156 weeks, about 36 months | Initial training plus development validation; only development outcomes determine the research shortlist |
| Sealed holdout | 52 weeks, about 12 months | Organizer-only, one frozen batch; no team feedback or changes before complete release |
| Catch-up | 8 weeks, about 2 months | Most recent reserved observations after holdout; check the already selected frozen entries |
| Prospective paper observation | At least 8 weeks after source freeze | Operational and forward risk evidence, not a substitute for a year of economic evidence |

The research span is long enough to provide several chronological development blocks without shortening the financial sample merely to save runtime. A one-year holdout offers more weekly observations than a short recent slice, while a fixed eight-week catch-up addresses recency. Neither duration ensures that all important regimes occur. At weekly decision frequency, a year contains roughly 52 decisions, not hundreds of independent bets because returns are marked daily. Eight catch-up weeks are a freshness and operational gate, with limited statistical power; do not rank strategies by an annualized ratio from that short period.

The catch-up window is reserved before research and remains inaccessible until after the holdout selection is fixed. If it includes observations preceding source freeze, label them historical replay. Only observations actually collected after source freeze are prospective. Do not count overlapping catch-up and paper observations as two independent confirmations.

An already observed historical period cannot be certified as untouched by renaming it. Require a lineage receipt stating who saw each window and which decisions it informed. If an untouched holdout of the required length is unavailable, a rapid historical screening edition may proceed under the label historical validation, but it cannot confer fresh-holdout qualification. Prospective evidence then accumulates after freeze. Do not promise a new year of independent market observations in a few hours or shorten the sample after weak results.

Preserve exact native exchange identifiers throughout acquisition, notices, contract lives,
evaluation and the standalone SDK. Encoding is not an economic eligibility rule: an ASCII-only
implementation cannot exclude otherwise eligible native crypto perpetuals. Validate NFC identity,
bounded Unicode letters and numbers, the exact ASCII quote suffix and safe path components without
case folding, compatibility normalization or silent aliasing. Metadata and the existing contract
life, age, persistence and economic exclusions still determine eligibility.

Historical source reconstruction requires a separate reviewed receipt before performance is
examined. For an edited announcement, retain the original publisher time and evidence separately
from the operative schedule's effective availability. Use the later evidenced availability bound
for every visibility, universe and exit calculation. A publisher's explicitly described
nonoperative edit may support a documented inference that the operative projection was unchanged;
it does not establish the complete original body or its exact first-public time. Bind each review
to the raw source, operative projection, quoted scope and evidence hashes. Such a generation is
reconstructed historical evidence and cannot receive fresh-holdout qualification.

Unavailable trade observations remain missing. Preserve independently evidenced official
settlement times and record exact unknown intervals with their failed primary-source checks.
Every official evaluation must fail integrity if a nonzero long or short position, active pending
order, forced exit, funding charge, notional calculation or valuation endpoint needs an unknown
price. Include dependencies across the preceding valuation boundary. An account with no affected
position or active order may continue with genuine missing feature history. Apply this rule to
all official development, control, integrity, final, catch-up and forward paths. Keep ordinary
budget charges; a coverage failure cannot become zero PnL, a valid cash entry or a free new trial.

Before accepting a generation, also prove that every unknown volume interval cannot change an
eligible persistence pool or subsequent universe rank. Otherwise the generation fails its data
gate. A final delisting can establish that a contract life cannot trade on a later pool's required
preceding Sunday, but final Top-40 exclusion alone is insufficient when persistence is computed
earlier. Bind the exact life, closure, mapping, intervals and proof to immutable provenance.
Participant training mounts reveal neither future gap details nor host source paths. Forward
lineage must preserve these classifications and refuse unsupported exposure expansion.

## Teams must implement chronological separation

Every submission must include a split manifest, training procedure, model and feature configuration, experiment ledger and a short explanation of the proposed economic mechanism and its falsifier. The manifest names training and development boundaries, each outcome's horizon and availability time, the fitting schedule and all purged intervals. The host supplies canonical window IDs and enforces access; a team statement alone is insufficient.

For each development block, train only on preceding observations. Use expanding training history by default. Exclude training outcomes whose intervals overlap the next block; apply a gap of at least seven days or the longest outcome horizon, whichever is longer. Past feature history may cross a boundary because it is available at the decision time. A purge is about future outcomes, not a requirement to discard legitimate backward-looking features.

Fit scalers, imputers, feature selectors, models and portfolio estimation choices using permitted training history. Do not fit them on the entire research and validation panel and then split the already fitted output. Random row splits across dates, future membership, immature labels and full-period normalization are prohibited. Time-ordered splitting and an explicit gap have established support in the [TimeSeriesSplit documentation](https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html); the tournament additionally needs outcome-interval and data-availability checks.

Development feedback is research feedback and therefore consumes its independence. Do not present it as the final untouched test. During sealed evaluation a preregistered online model may refit using only outcomes that have matured before its current decision. Its features, hyperparameters and fitting rules stay frozen; nobody may tune them after seeing sealed results.

The organizer must approve the four robustness perturbation rules before the first market-performance result. Require material changes to active causal controls or permitted training history: use plus/minus 20% changes to active continuous horizons or training spans where available, with alternatives for discrete or parameter-free rules frozen and approved in advance. Changes to unused parameters, unchanged rounded values and duplicate variants do not count. Apply the declared rules to the frozen chosen main candidate, preserving causal fitting and permitted-history boundaries, rather than selecting convenient neighbors afterward. For a shortlisted candidate, all four must retain positive pooled development growth at normal and stressed costs, meet the same drawdown and trading-budget limits, and retain at least 75% of its unrounded development ranking score. The two ablations are explanatory diagnostics, not a license to select a better variant. If robustness fails within the fixed budget, withdraw the candidate rather than add trials. These checks reduce obvious brittleness; they do not prove generalization.

## Control trading activity through economic quantities

Use a maximum annualized one-way realized turnover of 12 equity turns, at both execution-cost scenarios, and a maximum annualized fill-cost drag of 3% at normal costs and 6% at doubled costs. These are proposed turnover and expense budgets, not estimates of an optimal trading frequency. With a modeled base charge of 7.5 basis points per filled side, twelve one-way turns imply approximately 1.8% annual base execution expense before extra exit charges; the full cost gate includes those extras. Funding remains separately reported and included in net returns.

Define turnover as half the sum of absolute filled notional divided by the engine's hourly equity reference, annualized by elapsed days. Define fill-cost drag using that same reference. Include entries, reductions, flips, stops and lifecycle exits. These annualized turnover and fill-cost qualification gates apply only to the complete development and holdout windows, not short selected subperiods. Catch-up has no standalone or combined-window annualized trading-budget gate; continue recording all fills, execution costs and funding, and enforce the frozen implementation and continuous account-risk checks there.

Report fill count, distinct position episodes, sign flips, holding time, stopped positions, turnover by reason, costs, funding and net return per unit turnover. Fill count alone is unsuitable as a primary cap because one economic trade can fragment into many partial fills. Do not require an arbitrary number of trades merely to make a low-frequency strategy trade more.

Safety exits always execute or remain pending under liquidity constraints. A budget cannot block a stop or mandatory reduction to preserve a score. If a protective exit makes the evaluated turnover or cost budget fail, record the failure; do not hide the exit. No-trade bands, retention and partial rebalancing are permitted causal strategy choices and must be specified before validation.

## Drawdown and portfolio risk are binding

Valid target gross may range from zero to 100%. Cash and reduced exposure are ordinary valid actions. Remove any minimum allocation rule that forces full deployment. Preserve exposure, concentration, liquidity, point-in-time membership and position-stop controls, with at most 20 positions, no minimum count or weight, absolute target weight at most 30%, and position stops from 2% through 30% in the executable trading contract.

Propose a maximum permitted drawdown strictly below 15% in both normal and doubled-cost accounts. Measure marked equity hourly, including starting equity, every charge and the beginning-to-end peak; also publish the daily drawdown for comparison. The shared portfolio governor must request liquidation and forbid new increases once drawdown reaches 15%. It remains halted for the rest of that evaluation. Stops, gaps, sparse trading and participation limits can cause an overshoot: the governor is an action rule, not a guaranteed loss ceiling. A halted or overshooting candidate does not qualify.

The governor operates on each execution scenario's own causal account state under the same frozen rule. Therefore the normal- and doubled-cost results are full-policy scenario evaluations and can have different subsequent executions. Keep any fixed-target-book sensitivity output separately labeled. Do not inject one scenario's future equity into another or pretend these two interpretations are identical.

Carry positions, pending orders, account equity, risk state and the high-water mark from the start of sealed holdout through catch-up and prospective continuation. Do not reset the risk budget at an administrative boundary. Development folds may have isolated initialization for diagnostics, but the pooled development ranking stream must also be continuous and executable. Catch-up reports include incremental behavior and the continuous high-water mark.

## Qualification before ranking

Every finalist must pass integrity, declared data access, source and model freeze, and data-freshness checks. Require strictly positive net compound growth at both cost scenarios, drawdown below the risk limit, and turnover and cost budgets within their limits. These requirements apply to pooled development when choosing the shortlist, and separately to holdout when selecting paper candidates. Passing one window cannot compensate for failing another.

For holdout economic qualification, also require a positive lower confidence bound for mean net daily return at doubled costs. Use 5,000 stationary block-bootstrap resamples with a geometric mean block length of 14 daily observations and seed 20261026. Each resample has the original return-series length: start at a uniform daily index, continue to the next index with probability 13/14 (wrapping at the end), and otherwise restart at a uniform index. Use the linearly interpolated lower alpha quantile of resampled mean returns as the percentile lower bound, where alpha is 0.05 divided by the number of frozen finalists. Count every frozen finalist in that denominator even if it later fails or withdraws. A candidate without enough evidence is inconclusive and cannot receive economic qualification. Report both cost scenarios, bootstrap assumptions and trial-count sensitivity; sensitivity is diagnostic and cannot replace the frozen qualification procedure. Block resampling and field adjustment do not guarantee validity under every return process. An eight-week catch-up is not a second opportunity to clear this confidence test.

Rank only candidates that pass every applicable gate. Let G be the smaller annualized net compound growth across the two cost scenarios and D the larger hourly maximum drawdown. Use:

`ranking_score = G / max(D, 0.05)`

This is a conservative return-to-drawdown score, with a five-percentage-point denominator floor, rather than an unmodified Calmar ratio. The floor prevents an almost-flat account from gaining an enormous score from a near-zero denominator. Higher score wins. Round this score to six decimals for ordering; ties prefer lower D, then higher worst-quarter doubled-cost net return, then higher doubled-cost Sharpe, then the frozen source hash. Use four fixed 13-week quarters over a 52-week ranking window. Publish all underlying unrounded measurements.

Positive-fold counts, family uniqueness and a high training Sharpe cannot promote a failed candidate above a qualified one. Uniqueness remains a separate constraint on the selected set. Freeze the shortlist before observing holdout; select no more than two paper candidates after holdout. Zero is an acceptable result. Catch-up can remove a selected candidate for a frozen risk, integrity or execution failure; it cannot reorder the winners, promote a previously failed candidate or trigger a parameter revision. An incremental catch-up loss is reported and pauses promotion for independent review, rather than prompting a refit or a new winner.

After catch-up failure, keep the original sealed ranking as history. Do not recycle the now-observed period as an untouched test for a revised entry.

## Why fewer experiments and separate evidence matter

Searching many configurations on the same observations increases the chance of selecting a misleading historical result. The [backtest-overfitting research by Bailey and colleagues](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf) motivates recording the search and distinguishing selection from confirmation. It does not establish that twelve trials, these window lengths or this ranking formula are optimal. Those numbers are resource and risk choices made for this edition.

## Implementation acceptance checks

Before launch, demonstrate that the evaluator refuses an exhausted ticket, active-time or token budget; hashes all evaluated configurations; prevents future or overlapping training outcomes; isolates sealed and catch-up data; and preserves counters through a failed process. Demonstrate that cash is valid, portfolio reductions cannot be blocked by a trade budget, hourly risk includes fees and funding, and account state continues across stage boundaries.

Exercise qualification with synthetic cases: negative net growth never qualifies; all-cash cannot win; a drawdown breach fails despite high Sharpe; at equal growth lower drawdown improves the score until the declared floor; field correction cannot shrink after seeing failures; a losing field can return no winners; catch-up cannot change source or promote a replacement. Validate partial fills, stop-induced hedge changes, pending exits, scenario-dependent governors and deterministic replay.

Require a new Git-free allowlisted kit, fresh participant sessions, complete executed source/runtime/data provenance and one independent adversarial review. Do not transfer earlier strategies, results, diagnostics, organizer conversations, memory, host skills or review records. Missing enforcement or freshness evidence blocks activation. A written design does not establish implementation readiness.


## Implemented team facilities

The canonical implementation is `crypto_trade.tournament.v9.organizer` and its `t9` participant
client. The organizer owns evaluation, data generations, clocks, tickets, inference transport,
execution, reports and review. Teams implement only `build_strategy(configuration)` and
`decide(ctx)`, with optional `fit(training_context)`. The standalone `t9sdk` supplies generic
features, a training-only learned pipeline, portfolio sizing, covariance estimation, factor
neutralization, volatility scaling, no-trade bands and partial rebalancing. A custom strategy
can use the same causal data/account contract. No participant strategy example is exported.

Initial training observations are separately clipped into a read-only mount. `t9eda` provides
verified panel, funding, membership and coverage access to that mount. During evaluated paths,
`ctx` exposes only completed historical observations and actual scenario-specific holdings,
equity, high water, pending reductions and halt status. The host training view supplies matured
labels after the declared gap and outcome purge; learned preprocessing belongs inside `fit`.
These facilities reduce implementation work. Arbitrary Python still needs source review and
frozen-control audit; the infrastructure does not prove an arbitrary economic thesis or audit
all private conceptual selection.

`validate` uses organizer synthetic observations and exposes structural status only. `evaluate`
returns fixed rounded pooled and fold aggregates. Full curves, raw decisions, worker errors,
fitted states and individual development observations stay organizer-only. Exact retries reuse
an immutable result keyed by source, configuration, data, windows, policy, implementation,
runtime, scenario and account/learned-state initialization. Beginning a failed configuration is
recorded conservatively rather than creating an unmetered feedback channel.

Historical screening is the default. At field freeze, pin the next prospective Monday and its
52-week end. An eight-week operational checkpoint cannot confer economic qualification.
Prospective replay requires an actual publication or missed-decision record for every Monday
from the end of historical data, including the gap before that prospective sample. Execution
can begin no earlier than the three-hour delay or actual publication completion, whichever is
later. Misses produce operational reductions; records and committed account prefixes cannot
be rewritten. Continue replay from the original frozen algorithm and account path, retaining
learned state, high water and pending orders. Promotion pauses remain sticky pending an
independent recorded disposition; catch-up never reranks or supplies a replacement.

## Delivery status

Implementation, synthetic verification and live launch qualification are separate states. See
[IMPLEMENTATION.md](IMPLEMENTATION.md) for current work and executed evidence. No participant,
sealed historical evaluation, live desk or schedule is activated by this implementation.
