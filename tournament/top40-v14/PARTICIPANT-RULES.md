# Generalization requirements

Build a deterministic strategy whose economic predictions can be tested with the authorized
feeds. Its source, configuration, seeds, feature availability and causal refit schedule must
be reproducible. Trade through the supplied interface, with costs, funding, participation
limits and the full account included in every comparison.

## Before feedback

Register your mechanism, observable proxies, predicted signs and timing, costs, adverse-state
exposure, failure regimes and falsifiers. State what the data cannot identify. Separate
forecast components from risk controls. Map every essential component to an executable
control and a measurable prediction.

Predeclare chronological training folds, mature-label cutoffs and refit rules. Predeclare
component ablations, simple risk-matched comparisons, negative controls, parameter variants,
concentration and regime tests, and execution and market stresses. A hedge is assessed by
its intended exposure and downside effect at comparable risk; a forecast contribution must
show the predicted net-economic or predictive effect. Do not infer an economic mechanism
solely from a combined strategy's positive return.

Each feedback request must state the question it will answer. The host commits the
registration before producing its results. A changed hypothesis starts a new logged
registration while research remains open. Completed evaluations and contrary results remain
in the research record.

## Required submission evidence

For every declared training fold, retain the complete net result, uncertainty, risk,
turnover, expenses and activity. Fit only on information and labels available at the cutoff.
Do not choose the folds or change the comparison after seeing their results.

Run every mandatory diagnostic. Preserve comparisons that contradict the claim. An
unsupported or inconclusive essential claim blocks submission. Missing evidence cannot be
replaced with an explanation or a high development Sharpe. A risk-control ablation need not
increase profit; the comparison must test the effect registered for that control.

Demonstrate bounded losses and correct behavior in the declared market and execution
stresses, including adverse funding, deteriorating liquidity, concentrated correlated moves,
universe exits and missing information. Stress need not be profitable in every case. Keep
software fault/restart evidence separate from economic resilience.

The governing executable rules contain the numeric gates, uncertainty settings, scenarios
and budget. Exploration must leave the reserved mandatory diagnostic capacity. Roles,
handoffs, retries and later rounds share the original limits. Stop early when justified;
record the evidence, consumed feedback, remaining resources and a specific stopping reason.

## Freeze and evaluation

Freeze one complete executable and evidence package. Passing the economic, generalization,
execution, activity and tail-risk gates precedes ranking. Ranking emphasizes reliable net
Sharpe, with chronological stability and dependence-aware uncertainty. Small frequent gains
do not excuse large tail losses, concentrated bets or financing dependence. Normal and
doubled-cost results are cost views of one strategy, not independent experiments.

Only your own authorized research feedback is available during development. Sealed
evaluation never permits a revised candidate, replacement parameters or a changed story.
Zero qualifying strategies is a valid result.

## Isolation and deterministic execution

Use only the supplied kit, authorized data and your lane. Do not seek another team's work,
host files, external data, credentials or additional agents. Freeze seeds and refits. The
trading strategy cannot call a language model or network service. Changes to symbol names,
input order, units or future inputs must not alter earlier economic decisions.

Reports must state actual UTC periods with exclusive ends, cost scenario and evidence
class. Mark partial weeks. Keep research, sealed historical, bridge and forward returns
separate and carry the complete account across their seams. Statistical eligibility alone
does not select or authorize a paper desk. Paper trading permits no real orders or capital.# What the host measures, exactly

This section states the arithmetic that decides your submission, the numbers a real candidate has
to beat, and what each host command costs. It is written so that you can predict the verdict
before you spend a round on it.

## The comparison that decides eligibility

For every essential component you register, the host runs your strategy and a control over the
same training window and compares them **day by day** on net return, after fees, funding and
slippage.

```
effect         = mean over days of (your book's daily net return - the control's daily net return)
interval       = one-sided 95% stationary bootstrap, 10,000 resamples, 14-day blocks, seed 141414
fold fraction  = share of the 8 chronological folds whose mean difference is positive
declared floor = the minimum_effect you put in registration.json for that component
```

A component is supported only when **all three** hold:

1. `effect >= declared floor`
2. the lower bound of the interval is above zero
3. `fold fraction >= 0.625` — five of eight folds, not six

If any essential component is unsupported, the candidate is ineligible. There is no averaging
across components and no partial credit.

## What the ablation actually is — read this before writing code

The ablation is **not** an empty book. It is an equal-weight **long-only hold** of the first N
names of your universe, sized to the same volatility target, with the same stops and the same
costs. On the training window it earned **+9.03% with Sharpe 0.76**.

So the question is never "does my strategy make money". It is:

> Does my signal beat simply holding the market, net of costs, on most folds?

A book can be sane, diversified, volatility-targeted and profitable, and still be worth exactly
zero by this measure. Six candidates in this edition proved that, including three that passed
every numerical gate.

## Measured examples from real candidates

| candidate | ablation effect | interval | folds | verdict |
| --- | --- | --- | --- | --- |
| near miss | +9.06e-05 | [-1.91e-05, +2.19e-04] | 0.625 | failed: interval crosses zero, 10% under a 1e-04 floor |
| sane book, no alpha | +4.15e-05 | crosses zero | 0.500 | failed |
| liquidity tilt | +4.01e-07 | [-1.96e-05, +2.17e-05] | 0.750 | failed: indistinguishable from zero |
| funding carry (long/short) | -1.11e-04 | [-3.78e-04, +1.55e-04] | 0.375 | failed: lost to the market |

The near miss is the useful one. It passed every numerical gate, passed the fold requirement, and
still failed because +9.06e-05 is below a declared floor of 1e-04 and its interval included zero.
That is what "close" looks like here.

## The resolution of the instrument

With eight folds of daily observations the paired standard error is about **6e-05 per day**. An
effect below roughly **1e-04** cannot be certified however true it is: the interval will contain
zero. This is why the shipped template declares a floor of 1e-04. Declaring a smaller floor does
not make a smaller edge certifiable — the interval decides that, not the declaration.

## The numerical gates that decide whether your book is judged at all

| gate | limit |
| --- | --- |
| maximum hourly drawdown | 12% |
| worst day loss | 5% |
| active hour fraction | at least 10% |
| annual one-way turnover | at most 104 |
| annual fill cost fraction | at most 5% |
| maximum symbol gross share | 0.25 |
| maximum underwater duration | 8,760 hours |
| account safety | never halted or ruined |

`docs/RULES.json` carries the authoritative values for this edition.

**Fail-fast.** If your main replay fails any of these, the host stops there: the comparators, the
four robustness variants and both reviews are not run, you receive `mechanism.status = "not_run"`
with the reason, and you have spent about ten minutes instead of forty-five. A failed main can
never become eligible, so this is a gain, not a penalty.

## Robustness

Four variants of your strategy source, each a material parameter change, each measured against the
same gates. **All four must pass.** Two of four failing makes the candidate ineligible even when
the main is excellent.

## The eight stresses

Your book must show bounded loss and correct behaviour under: directional gap, trend-reversal
whipsaw, correlation concentration, adverse funding, execution liquidity, lifecycle universe exit,
missing or stale information, and joint shock with restart. Stresses need not be profitable, but
they must not breach the bounded-loss or validity checks.

## What a round costs, measured on this host

| operation | cost |
| --- | --- |
| one replay of the training window | 4.5 to 9 minutes (median 4.5 on an idle host) |
| a complete evaluation: main + 3 controls + 4 robustness + 2 reviews | about 45 to 70 minutes |
| an evaluation whose main fails its gates (fail-fast) | about 10 minutes |
| your own backtest on the training mount | seconds, free |

The round is **90 minutes** and the evaluation needs roughly 45, so **commit by minute 38**.
`t14 budget` reports the exact seconds you have left. The host refuses `simulate` once the
remaining clock cannot fit an evaluation and you already hold a measured candidate — that refusal
exists because a simulation started too late costs the entire round: the evaluation never finishes
and you learn nothing.

## What you receive back

`t14 evaluate` returns and writes `eval_result.json` containing: the candidate identity, the
numerical status, both cost scenarios, per-fold results, the eight stress outcomes, every
component comparison with its effect, interval and fold fraction, both independent reviews with
findings, the four robustness verdicts, and `robustness_detail`, which names the failing check and
the fold fraction for each variant. Read `robustness_detail` first: it tells you which gate to fix
rather than that something failed.

## How to succeed

1. Read this file and `docs/API.md` once, properly.
2. Form one falsifiable thesis about why a signal predicts net returns in these perpetuals.
3. Screen it locally against the training mount. Local backtests are free; host replays are not.
4. Run `t14 simulate` on the exact source and configuration you will submit — `t14 evaluate`
   refuses a pair that has not been measured, because a submission is not a measurement.
5. Evaluate one candidate at a time and leave time for a second attempt each round.
6. When you are told which gate failed, fix that gate rather than rewriting the strategy.
7. Keep fold dispersion in mind: one weak fold out of eight is tolerated, two are not.
8. A candidate that beats the control by less than about 1e-04 per day is not measurable here, no
   matter how plausible the story. Prefer a stronger, simpler signal over a broad weak one.