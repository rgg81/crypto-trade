"""Retain a team's best qualifying round only after the complete outer batch is observed."""

from crypto_trade.tournament.v9.artifacts import digest


def best_rounds(batch, results):
    if batch["identity"] != digest({k: v for k, v in batch.items() if k != "identity"}):
        raise ValueError("frozen outer batch changed")
    expected = {(entry["team"], entry["round"]): entry["identity"] for entry in batch["entries"]}
    observed = {(row["team"], row["round"]): row for row in results}
    if (
        len(expected) != batch["candidates"]
        or len(observed) != len(results)
        or set(observed) != set(expected)
    ):
        raise ValueError("every original outer candidate outcome is required")
    for key, row in observed.items():
        if row["status"] not in ("outer_selection_pass", "ineligible"):
            raise ValueError("unresolved organizer incidents prevent selection")
        if row["batch"] != batch["identity"] or row["candidate"] != expected[key]:
            raise ValueError("outer result belongs to another candidate batch")
        if row.get("result_identity") != digest(
            {k: v for k, v in row.items() if k != "result_identity"}
        ):
            raise ValueError("outer result changed")
    eligible = [row for row in results if row["status"] == "outer_selection_pass"]
    retained = {}
    for row in sorted(eligible, key=lambda r: (-r["score"], r["round"], r["source_sha256"])):
        retained.setdefault(row["team"], row)
    return list(retained.values())
