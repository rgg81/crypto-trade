"""Cumulative organizer diagnostics; ticket counts never imply independent trials."""

from __future__ import annotations

import collections
import math
import re

from crypto_trade.tournament.v9.artifacts import digest

from .plan import sha256


def summarize_search(rounds, *, expected_rounds):
    """Keep failed/rejected tickets and unsettled usage when retaining a team's best round.

    Snapshots must come from organizer ledgers, including closed unsuccessful rounds. This is
    a report consumer; live admission and immutable archival remain separate requirements.
    """
    if type(expected_rounds) is not int or expected_rounds < 1:
        raise ValueError("the preregistered round count is required")
    if [row["round"] for row in rounds] != list(range(1, expected_rounds + 1)):
        raise ValueError("complete ordered round history is required")
    teams = {row["team"] for row in rounds}
    if len(teams) != 1 or not re.fullmatch(r"team-0[1-8]", next(iter(teams))):
        raise ValueError("round history must belong to one V10 team")
    kinds, statuses = collections.Counter(), collections.Counter()
    identities, completed = set(), {}
    usage = dict(active_seconds=0.0, tokens_used=0, tokens_reserved=0)
    for row in rounds:
        if type(row["round"]) is not int:
            raise ValueError("round identifiers must be integers")
        for key in usage:
            value = row[key]
            permitted = (int, float) if key == "active_seconds" else (int,)
            if type(value) not in permitted or not math.isfinite(value) or value < 0:
                raise ValueError("resource usage must be finite and nonnegative")
            usage[key] += value
        seen = set()
        for ticket in row["tickets"]:
            identity = sha256(ticket["identity"])
            kind, status = ticket["kind"], ticket["status"]
            if identity in seen:
                raise ValueError("duplicate durable ticket within a round")
            seen.add(identity)
            if kind not in ("baseline", "main", "robustness", "ablation") or status not in (
                "begun",
                "complete",
                "failed",
                "rejected",
                "cached",
            ):
                raise ValueError("unknown ticket category or outcome")
            if status in ("complete", "cached"):
                result = sha256(ticket["result_sha256"])
                if status == "cached" and completed.get(identity) != result:
                    raise ValueError("exact reuse requires its original completed result")
                if identity in completed and completed[identity] != result:
                    raise ValueError("one evaluation identity cannot change its result")
                completed[identity] = result
            kinds[kind] += 1
            statuses[status] += 1
            identities.add(identity)
    return dict(
        schema="top40-v10-search-summary-v1",
        team=next(iter(teams)),
        rounds=expected_rounds,
        history_sha256=digest(rounds),
        **usage,
        category_ticket_counts=dict(kinds),
        status_counts=dict(statuses),
        distinct_evaluation_identities=len(identities),
        completed_evaluation_identities=len(completed),
        unresolved=usage["tokens_reserved"] > 0 or statuses["begun"] > 0,
        interpretation="Ticket counts are not independent trials or complete exploratory search. "
        "Reserved usage remains reserved; this report does not settle billing or authorize work.",
    )
