# Operating manual for one round

## How a round works

You work in `/work/lane`. When the round ends the host measures whatever is in the lane —
`strategy.py` together with `configuration.json` — with the same engine and the same gates as
every other team, and writes `feedback.md` and `feedback.json` there.

Nothing else is required. No command has to be run, nothing has to be submitted, and nothing can
be refused. Your two files are the entry. A round is 90 minutes of wall time.

## Every round must add something

The host keeps every measured book and scores you on your **best** round. Resubmitting the book you
already measured therefore gains you nothing: it scores exactly what it scored before, and the round
is spent. A round that repeats the previous one is a wasted round.

So each round must be materially different from the last one. That does not mean it has to be
bigger or more aggressive — an honest round looks like one of these:

    a different hypothesis about why a price moves
    the same hypothesis with a genuinely different construction (horizon, ranking, sizing)
    the same book made more robust (fewer names, wider stops, lower turnover)
    the same book with a defect from your feedback repaired

"Materially different" is decided by what your files say and do, not by a comment claiming a change.
If your best idea survives a round unchanged, say so in your notes and spend the round testing the
next idea instead.

## Measure locally, and often

The training mount is real data and the kit carries the same SDK the host uses. Write your own
backtest script in `/work/lane` and run it as many times as you like: it is free, it is yours, and
a hundred local runs cost less than one host replay.

The host's own engine is available and optional:

    t14 simulate SOURCE --configuration CONFIG    your exact bytes through the host engine
    t14 evaluate ...                              full evidence: per-fold results and the controls

Both cost 7-15 minutes of the single core this tournament runs on, so use them at most once per
round, on the candidate you actually believe in. The end-of-round measurement happens whether or
not you use them.

## The only thing that counts as measurement

A number you compute locally guides your search. A number the host computes is evidence. Never
write a self-reported figure into a file and treat it as a result: only the host's measurement
counts, and it is written into your lane whether you ask for it or not.

## The book contract (hard limits the engine enforces)

    at most 40 positions in the book
    absolute target weight per position at most 15% of equity
    gross exposure at most 1.0
    stop distance between 2% and 30%

A book that breaks any of these is refused at every decision: it does not trade at all, the round
shows zero activity and no Sharpe, and the refusal names the limit that was broken. Twenty-four
names is the most common way to hit this, because a diversified book naturally reaches for it.

## Structural contract

    t14 preregister --schema        exact structural contract
    docs/RULES.json                 the calibrated economic policy

The additive endpoints are `mean_net_return` for forecasts, `mean_downside_squared_return` or
`mean_concentration` for risk controls, with `increase` for forecasts and `decrease` for risk
controls. Current account comparisons use 24-hour outcomes, zero minimum information lag and
volatility or gross-exposure risk matching.

`comparators.json` maps each test id to a `source` (a local path) and a `configuration`; reuse the
same three comparator bundles across the required periods and costs. `robustness.json` is a list of
four source and configuration objects: your main source plus three distinct material parameter
configurations.

## What the host reports, and what each number means

    net Sharpe            the book's own risk-adjusted return
    development year      the out-of-sample year; it must reach 0.50
    drawdown              peak-to-trough on the account; the limit is 12%
    recovery duration     longest underwater stretch in hours; the limit is 13,140 (1.5 years)
    turnover and cost     annual one-way turnover <= 104, fill cost <= 5% of equity
    concentration         no single symbol above 25% of gross
    breadth               effective breadth 1/sum(w^2) at least 12 on every declared book
    net exposure          absolute net exposure at most 5% of equity at every decision
    market beta           absolute beta to the equal-weight universe at most 0.15
    positive folds        at least 5 of 8 out-of-fold periods must make money

Every failed check is named in `feedback.md`. That is the list you work from next round.

## The test that actually decides

Passing the book's own gates is not a signal. The mechanism test asks whether your book beats a
matched control — the same universe and the same execution, with only the signal changed. In these
perpetuals that control is holding the market, and it is a strong benchmark: a book with excellent
Sharpe can still lose to it, which means its Sharpe was beta, not skill.

The test is pooled over all out-of-fold days, and it asks three separate things:

    is the effect positive?      the one-sided 5% interval must exclude zero
    is it worth having?          the pooled point estimate must reach 1e-04 per day
    is it consistent?            at least 5 of 8 folds must be positive

A negative or inconsistent result is recorded as evidence against you; a positive but small one is
inconclusive and worth another round. The instrument resolves about **1e-04 per day** on a
three-year window, so an effect much below that cannot be certified however clean the backtest.
Chase a large, explainable, economically motivated effect, not a clever reshuffle of exposures.

## Refusals you may still meet

    "has never been replayed on the training window"   you edited after simulating; simulate again
    "source failed organizer structural review"        a ticker, ISO date or epoch number is in the
                                                       source; selection must come from ctx.universe
    "budget_or_freeze_refusal"                         only applies to the optional host commands;
                                                       it never stops the end-of-round measurement

## Between rounds

Rounds 2 and 3 start with `/work/lane/previous-round/` holding your own files and the feedback of
the previous round. Read `feedback.md` first: it names your measured numbers and every failed
check. Copy your files into `/work/lane`, improve them, and do not restart from the template unless
you deliberately discard the earlier work.