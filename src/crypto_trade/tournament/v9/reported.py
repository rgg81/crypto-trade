"""What a team's scorecard reports and the ranking never reads (spec §9; Task 31).

A light module of its own: ``publish`` builds the scorecard's ``reported`` section from
``REPORTED_FIELDS``, and ``docs`` renders RULES §6 "reported, never ranked" from the same list, so
the two can never disagree -- without the docs renderer importing the organizer's runtime.
"""

from __future__ import annotations

from crypto_trade.tournament.v9.policy import POLICY, Policy

REPORTED_FIELDS: tuple[tuple[str, str], ...] = (
    ("cagr", "CAGR"),
    ("sharpe_fold", "{fold}× Sharpe"),
    ("dsr", "DSR (witnessed trials)"),
    ("sharpe_ci", "bootstrap Sharpe CI"),
    ("cost_ladder", "cost ladder"),
    ("regime_cells", "BTC regime cells"),
    ("stops", "stop statistics with the no-stop counterfactual"),
    ("events", "delisting and no-notice events"),
    ("cash_drag", "cash drag"),
    ("breadth", "breadth"),
    ("turnover", "turnover"),
)
"""``(key in the scorecard's "reported" section, label)``, in order; ``{fold}`` is the fold cost
multiplier."""


def reported_labels(policy: Policy = POLICY) -> list[str]:
    """The "reported, never ranked" labels of RULES §6, in ``REPORTED_FIELDS`` order."""

    fold = format(round(float(policy.scoring.fold_cost_multiplier), 6), "g")
    return [label.format(fold=fold) for _, label in REPORTED_FIELDS]


__all__ = ["REPORTED_FIELDS", "reported_labels"]
