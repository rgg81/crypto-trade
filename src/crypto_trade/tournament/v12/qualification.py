"""Reuse continuous-path evidence calculations with the fixed eight-team denominator."""

from crypto_trade.tournament.v10.qualification import daily_evidence
from crypto_trade.tournament.v10.qualification import qualify_outer as _qualify_outer


def qualify_outer(plan, policy, **kwargs):
    if kwargs["candidates"] != 8:
        raise ValueError("the original eight-team field is the fixed confidence denominator")
    result = _qualify_outer(plan, policy, bootstrap_sample_ceiling=100_000, **kwargs)
    result["schema"] = "top40-v12-holdout-qualification-v1"
    result["evidence_class"] = "retrospective_out_of_sample"
    result["cross_edition_independent"] = False
    return result


__all__ = ["daily_evidence", "qualify_outer"]
