"""Clear the two states that make a round impossible to start or close.

Both come from the same place: a host operation that was interrupted leaves bookkeeping behind, and
the ledger then refuses every later operation for that team. The evidence is preserved; only the
stale claim on the round is released.

    started ticket that never finished   -> abandoned (the round is over; the work cannot resume)
    token reservation with no usage      -> settled with used=0 (a bound, not a charge)

This runs before each round so a crash costs one round, not the edition.
"""

from __future__ import annotations

import glob
import json
import sqlite3
import sys
import time


def main(argv):
    if len(argv) != 4:
        print("usage: v14_prepare_round.py <release> <team> <round>", file=sys.stderr)
        return 2
    release, team, number = argv[1], argv[2], int(argv[3])
    paths = sorted(glob.glob(release.rstrip("/") + "/ledger/research.sqlite"))
    if not paths:
        print(json.dumps(dict(team=team, round=number, note="no ledger yet")))
        return 0
    # The coordinator may hold the write lock while it finishes a turn; a cleanup that silently
    # fails leaves the stale ticket in place and the next round dies on it. Retry, then report.
    database = None
    for attempt in range(10):
        try:
            database = sqlite3.connect(paths[0], timeout=5)
            database.execute("SELECT 1 FROM metadata LIMIT 1").fetchone()
            break
        except sqlite3.OperationalError:
            if database is not None:
                database.close()
            database = None
            time.sleep(2)
    if database is None:
        print(json.dumps(dict(team=team, round=number, error="ledger busy; cleanup did not run")))
        return 1
    try:
        with database:
            # The ledger's start guards are global, not per team: a single begun ticket anywhere
            # makes every team's next round impossible to start ("an evaluation is running or
            # awaits reconciliation"), and a single unsettled reservation does the same to closing.
            # Between rounds, with the runner strictly sequential, any such row is stale by
            # definition. Leaving it turned one interrupted evaluation into 27 dead rounds.
            tickets = database.execute(
                "UPDATE tickets SET status='abandoned' WHERE status='begun'"
            ).rowcount
            plans = database.execute(
                "UPDATE diagnostic_plans SET status='incomplete_budget' "
                "WHERE team=? AND round=? AND status='pending'",
                (team, number),
            ).rowcount
            released = []
            rows = database.execute(
                "SELECT id, team, round, reserved FROM requests WHERE status!='settled'"
            ).fetchall()
            for request_id, owner, round_number, reserved in rows:
                database.execute(
                    "UPDATE requests SET status='settled', used=0 WHERE id=?", (request_id,)
                )
                released.append(
                    dict(request=request_id, team=owner, round=round_number, reserved=reserved)
                )
    finally:
        database.close()
    print(json.dumps(dict(team=team, round=number, abandoned_tickets=tickets, released=released, plans=plans)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))