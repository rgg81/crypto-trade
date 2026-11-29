"""Report whether a team's round is closed, without opening the ledger binding.

The runner needs this after every round command: a round that closed and then hung must be treated
as done, not as a failure that stops the edition. It reads the sqlite file directly on purpose —
constructing ResearchLedger validates the release binding against the current source, which a
running edition must not be asked to do.
"""

import glob
import sqlite3
import sys


def main(argv):
    if len(argv) != 4:
        print("usage: v36_round_state.py <release> <team> <round>", file=sys.stderr)
        return 2
    release, team, number = argv[1], argv[2], int(argv[3])
    paths = sorted(glob.glob(release.rstrip("/") + "/ledger/research.sqlite"))
    if not paths:
        print("absent")
        return 0
    database = sqlite3.connect(paths[0])
    try:
        row = database.execute(
            "SELECT closed FROM rounds WHERE team=? AND number=?", (team, number)
        ).fetchone()
    finally:
        database.close()
    if row is None:
        print("absent")
    else:
        print("closed" if row[0] else "open")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))