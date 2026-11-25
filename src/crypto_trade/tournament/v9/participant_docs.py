"""Allowlisted participant documentation. No organizer history or strategy recipes."""

SDK_QUICK_REFERENCE = """## Quick reference

Import all these public names directly from `t9sdk`; reading implementation files is optional.
Signatures below describe interfaces, not a choice of mechanism or control values.

- `Book(positions)`, `Position(symbol, weight, stop)`; `Book.symbols()` returns a tuple.
- `Feature(name, kind, hours, field='close')`; `FeatureSet(features).transform(ctx)` returns
  a DataFrame indexed by symbol with one column per feature name.
- `PipelineStrategy(features, model, *, gross=1.0, n=20, stops=0.10,
  no_trade_band=0.0, partial_rebalance=1.0)` takes a FeatureSet and a sklearn-compatible estimator.
- `portfolio(scores, universe, *, gross=1.0, n=20, stops=0.10, limits=BookLimits(),
  account=None, no_trade_band=0.0, partial_rebalance=1.0)` returns a Book;
  scores are indexed by symbol.
- `ctx.bars(field, *, hours, symbols=None)` returns a DataFrame with UTC hour rows and
  symbol columns.
  `ctx.universe` contains Member objects, not column names; each has `.symbol`.
- `training_context.design_matrix(features)` returns `(X, y)` indexed by `(time, symbol)`;
  the host invokes optional fitting. `ctx.account` is the actual account snapshot.

Detailed constraints and remaining interfaces are in /work/kit/docs/API.md. Consult only missing
or changed details; the verified interfaces here do not require a startup file read.
"""

WORKFLOW_PROTOCOL = """## Submission protocol

`build_strategy(configuration)` returns an object with `decide(ctx)` and optional host-called
`fit(training_context)`. The Researcher preregisters before feedback and hands filenames to
the Engineer before implementation. Standard preregistration is approved automatically.
Its JSON has exactly hypothesis, falsifier, robustness and ablations: two nonempty strings,
four robustness rules and two ablations. Each rule has parameter plus relative or value;
ablations use value. Controls must be active; declaration/fitting choices remain frozen.
`t9 validate SOURCE --configuration CONFIG` is structural. Official evaluations use
`t9 evaluate SOURCE --configuration CONFIG --kind KIND --out REPORT`, where KIND is
baseline or main.
`t9 budget` gives authoritative counters; handoff never resets them. `t9 freeze ID` selects
a completed identity. Full rules remain in /work/kit/docs/WORKFLOW.md; read only unresolved details.
"""

INLINE_ROLE_REFERENCE = SDK_QUICK_REFERENCE + "\n" + WORKFLOW_PROTOCOL

API_DOC = (
    "# V9 strategy and research API\n\n"
    + SDK_QUICK_REFERENCE
    + """

Supply one Python source file defining `build_strategy(configuration)`. It returns an object
with `decide(ctx) -> Book` and, optionally, `fit(training_context)`. Configuration is a bounded
JSON tree of scalar controls, small lists and dictionaries. It cannot embed observations,
serialized models, calendars or data payloads. Custom components belong in that source or
pinned public dependencies. File/network/clock access and organizer imports are unavailable
inside evaluated strategies. The library source is available to read in your kit.

## Decisions and actual account state

`ctx.universe` is the point-in-time Top-40 tuple of Member(symbol, rank, median_quote_volume).
`ctx.decision_time` is Monday 00:00 UTC. `ctx.limits` is the current BookLimits. `ctx.rng()` is
repeatable and causal. `ctx.previous_book` is the previous target; `ctx.account` holds actual
scenario-specific equity, cash, high_water, maximum_drawdown, halted and positions. Each actual
position exposes symbol, quantity, current weight, stop_price and pending reduction. A stopped
position may therefore differ from the previous target. Account snapshots contain no future
execution results. A halted account cannot increase risk.

Return `Book(tuple_of_Position)`; each Position has symbol, signed weight and stop distance.
Cash is `Book(())`. Gross is at most 1, positions at most 20, absolute target weight at most .30,
and stops .02 through .30. Cash is valid but zero growth cannot pass economic qualification.
Orders become eligible at least three hours after cutoff and after actual publication.
Participation, partial fills, funding, stops and lifecycle handling belong to the host engine.

## Causal observations

`ctx.bars(field, hours=..., symbols=None)` returns hourly bars strictly before decision_time;
fields are open/high/low/close/volume/quote_volume/trades/taker_buy_volume/taker_buy_quote_volume.
`ctx.open_interest(field, hours=..., symbols=None)` serves oi/oi_value only after availability.
`ctx.funding(days=..., symbols=None)` returns funding_time/symbol/rate/mark_price/interval_hours.
`ctx.benchmark(role, field, hours=...)` serves the BTC/ETH reference roles. Membership history
and announced lifecycle notices are available through `membership_history(weeks=...)` and
`notices()`. Fixed request shapes contain NaN for absent history. Do not replace missing
observations with future data or substitute current membership for historical membership.

## Training and features

`Feature(name, kind, hours, field='close')` supports return, volatility, mean, last and zscore;
feature windows range from 2 hours through 52 weeks. `FeatureSet(features).transform(ctx)` makes
a symbol-by-feature frame from permitted completed history.

The host calls optional `fit` initially and on the frozen refit schedule. The reserved
`training` configuration controls `horizon_days` (default 7) and `refit_weeks` (default 13).
TrainingContext exposes metadata, `bars`, matured `labels()` and
`design_matrix(feature_set) -> (X, y)`, with a (time, symbol) index. Every supplied outcome
finishes before the fit boundary after the max(7 days, horizon) gap. The label is the declared
forward close return. Scope all learned scaling, imputation, feature selection and fitting to
this context. Feature history may precede the training boundary within the supplied warm-up.

`PipelineStrategy(features, model, gross=..., n=..., stops=..., no_trade_band=...,
partial_rebalance=...)` implements this lifecycle using a sklearn-compatible model, training-only
median imputation and scaling. Seeds and supported model thread controls are pinned. You may
instead implement custom causal feature/fitting/portfolio logic through the same interface.
Freeze preprocessing, horizons and refit rules before sealed evaluation; adaptive causal
coefficient fitting does not authorize a hidden hyperparameter search.

## Sizing and risk facilities

`portfolio(scores, universe, gross=..., n=..., stops=..., limits=..., account=...,
no_trade_band=..., partial_rebalance=...)` validates universe, concentration and gross without
forcing full deployment. Stops may be scalar or symbol mapping. Retention uses actual account
weights; gross scaling is downward only. `make_valid` and `validate_book` are lower-level helpers.
`covariance(returns, periods_per_year=..., shrinkage=True)` supplies Ledoit-Wolf or sample
covariance. `neutralize(scores, loadings, intercept=True)` projects declared factor loadings.
`volatility_target(weights, annual_covariance, target=..., maximum_gross=...)` scales down risk.
Estimation inputs must be causal; no helper makes future inputs permissible.

## Open training-data research

`from t9eda import TrainingData` is available in the research lane, outside evaluated strategies.
`TrainingData()` verifies the read-only clipped mount selected by T9_TRAINING_DATA.
`panel(field, frequency='1h')` returns bar panels; coarser bars use first open, maximum high,
minimum low, last close and summed volume/trades. `open_interest(field)` uses availability
indexes. `funding()`, `membership()`, `notices()` and `coverage()` expose only clipped training
observations. Development/final/catch-up raw observations never enter this mount.
"""
)

WORKFLOW_DOC = (
    "# V9 team workflow\n\n"
    + WORKFLOW_PROTOCOL
    + """

The Researcher and Engineer share one active 60-minute clock and an aggregate ceiling of
1,000,000 input plus output tokens, including cached input. Use `t9 budget` for durable host
counters and `t9 handoff researcher|engineer MESSAGE` to transfer the shared lane. Retries do
not create new budgets. Unknown provider usage parks the lane for reconciliation.

Consult this workflow and the API quick reference, keeping short verified interface/progress notes
in your own lane. After compaction consult those notes and existing artifacts first; reread missing
or changed sections and inspect SDK excerpts only for unresolved details. Use bounded output:
target at most 1000 tokens for the TOTAL outer Code Mode cell, not per nested command. The 1500
stored-history estimator setting has a 20% serialization allowance and marker; it is not a BPE cap.
Read one named section at a time, rather than concatenating several files. Conservative admission
may stop before the visible counter reaches its ceiling. Check `t9 budget` before expanding context.
Save declared artifacts and hand off their filenames and notes, preserving shared resources.

1. Use `t9 init strategy.py` to create a neutral cash skeleton. Read the API and RULES mandate.
   The skeleton is an interface stub. Supply your own economic mechanism and falsifier.
2. `t9 preregister rules.json` records hypothesis, falsifier, four robustness rules and two
   ablations. `t9 preregister --schema` prints the structural contract without a host request.
   The JSON object has exactly `hypothesis`, `falsifier`, `robustness`, `ablations`: the first
   two are nonempty strings up to 4096 characters; the arrays contain four and two distinct
   rules. Each rule has exactly `parameter` plus `relative` or `value`; ablations use `value`.
   Describe the fitting/refit plan in declaration text and configuration; there is no fifth
   preregistration key. Each rule names a dotted configuration parameter; robustness uses `relative`
   (normally -.2 or .2) or an approved discrete `value`; ablation uses `value`. Organizer approval
   is completed automatically when a standard preregistration succeeds; no interactive approval
   is needed before proceeding. Every rule must change an active causal
   control; dead controls and rounded no-ops do not count. Frozen source receives a final
   control audit. Identical outputs under a material change are allowed.
   The Researcher writes this declaration and concise thesis/fitting notes, then uses
   `t9 handoff engineer MESSAGE` with the filenames before implementation. The Engineer preserves
   the declaration and implements, validates and evaluates within the same shared budgets.
3. `t9 validate strategy.py --configuration config.json` checks the interface on synthetic
   observations without a performance ticket or market-return feedback. Validation data is
   prepared by the host before clocks begin. A failed check exits nonzero and reports a bounded
   synthetic error. Implement and debug with the SDK and training view.
4. `t9 evaluate strategy.py --configuration config.json --kind baseline --out baseline.json`
   first repeats the free structural check; failure stops before spending a ticket or writing
   a report. A passing check permits the single baseline ticket. Up to five main configurations
   use `--kind main`.
   Configuration identity includes source, all controls/training choices/seeds and execution
   dependencies. Exact replay returns the cached JSON; behavior changes require another ticket.
   `t9 compare first.json second.json` compares host aggregates without another evaluation.
5. Freeze one completed identity with `t9 freeze ID` by expiry. Otherwise the last completed
   baseline/main is frozen. Host runs four robustness variants and two ablations after freeze,
   outside your full research hour. No strategy revision, main substitution or optimization
   follows diagnostic feedback. The twelve-ticket ceiling includes those six reserved checks.

Evaluation supplies fixed rounded pooled and four 13-week fold aggregates at normal and double
cost. Worker traces/errors, raw development observations, books and fitted state stay private.
Structural validation contains no market PnL. Failed attempts remain recorded. Official ticket
counts measure witnessed evaluations and cannot enumerate all private conceptual selection.

Qualification requires positive net growth at both costs, hourly drawdown below 15%, no halt,
annualized one-way realized turnover at most 12, and fill-expense drag at most 3%/6%. All
protective exits execute or remain pending; budgets never suppress them. Eligible entries rank
by min(CAGR1x,CAGR2x) / max(max(hourlyDD1x,hourlyDD2x), .05), with fixed ties. Robustness must pass
the same development gates and retain at least 75% of the main score. At most four finalists
and two paper candidates are selected; zero qualifiers is valid. Historical screening does not
certify fresh economic evidence. A future 52-week frozen sample is required for that claim;
an eight-week forward checkpoint reports operations and risk only. No future outcome licenses
retuning, reranking or replacement.
"""
)
