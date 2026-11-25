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
from pathlib import Path


def main(argv):
    if len(argv) != 4:
        print("usage: v27_prepare_round.py <release> <team> <round>", file=sys.stderr)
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
        with database:
            row = database.execute(
                "SELECT seconds FROM rounds WHERE team=? AND number=?", (team, number)
            ).fetchone()
    finally:
        database.close()
    # A round that was interrupted after its session opened leaves a session record naming a
    # conversation the provider no longer has. The coordinator resumes it, fails, and closes the
    # round as `recovery_required` in zero seconds -- the poison that killed six rounds in V14 and
    # the first round here. Zero recorded seconds means no work can be lost, so the claim is
    # released and the round starts fresh.
    # A killed coordinator leaves the research clock with an open segment, and the next attempt dies
    # with "segment is still open: end or recover it before starting". Recovery is the designed
    # response: it charges the elapsed time to the last heartbeat, marks the cause, and reopens the
    # round. Deleting the clock would silently forgive consumed research time.
    recovered = None
    clock_path = Path(release) / "native-clocks" / str(number) / f"{team}.json"
    if clock_path.exists():
        from crypto_trade.tournament.v27.release import load_release
        from crypto_trade.tournament.v9.clock import BudgetClock

        try:
            clock = BudgetClock.load(clock_path, policy=load_release(release).policy)
            segment = clock.recover(time.time())
            recovered = getattr(segment, "segment_id", None) if segment else None
        except Exception as error:  # a corrupt clock must be named, not crash the round
            recovered = f"failed: {type(error).__name__}: {error}"[:160]
    # A killed round leaves the relay's unix socket behind, and the next attempt refuses to reuse
    # it ("a segment relay never reuses a socket"). The socket belongs to a relay that no longer
    # exists; removing it is the only way the round can start again.
    socket_cleared = None
    stage_map = Path(release) / "native-stages" / f"{number}.json"
    if stage_map.exists():
        try:
            stages = json.loads(stage_map.read_text()).get("stages", {})
            stage = stages.get(team, {}).get("stage")
            if stage:
                socket_file = Path(stage) / "model.sock"
                if socket_file.exists() or socket_file.is_symlink():
                    socket_file.unlink()
                    socket_cleared = str(socket_file)
        except Exception as error:  # a malformed map must be named, not crash the round
            socket_cleared = f"failed: {type(error).__name__}: {error}"[:160]
    cleared = None
    if row is None or not row[0]:
        session = Path(release) / "native-rounds" / str(number) / "sessions" / f"{team}.json"
        if session.exists():
            session.unlink()
            cleared = str(session)
    print(json.dumps(dict(team=team, round=number, abandoned_tickets=tickets, released=released,
                          plans=plans, cleared_session=cleared, recovered_clock=recovered,
                          cleared_socket=socket_cleared)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))