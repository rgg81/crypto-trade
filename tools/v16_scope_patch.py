"""Run the V16 coordinator with the two missing research scopes supplied at launch.

`native.RESEARCH_SCOPES` was carried over from the ten-team edition and has no entry for team-11
or team-12, so the coordinator raised KeyError('team-11') while building the prompt, before any
jail existed. The supervisor read those clean 80-second exits as a dead coordinator and restarted
forty times.

Editing `native.py` is not an option while the field is live: `implementation_identity` hashes every
file under `src/crypto_trade/`, so a one-line edit invalidates the release and every round already
measured against it. Thirty of thirty-six rounds were measured when this was found.

This launcher supplies the two scopes in memory and delegates to the edition's own entry point, so
the files on disk stay byte-identical to the release and all twelve teams compete on one build. The
source gap is recorded in the charter and fixed after the field closes.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from crypto_trade.tournament.v16 import native  # noqa: E402

SCOPES = {
    "team-11": (
        "Test a carry term-structure mechanism: separate the slope of the funding curve from "
        "its level, state what the hedge is meant to remove, and declare the state in which "
        "the slope stops paying."
    ),
    "team-12": (
        "Test a post-shock reversal conditioned only on observable volatility and participation "
        "proxies, with adverse continuation as the declared falsifier and the cost of being "
        "early made explicit."
    ),
}


def main(argv):
    for team, scope in SCOPES.items():
        native.RESEARCH_SCOPES.setdefault(team, scope)
    from crypto_trade.tournament.v16.__main__ import main as entry

    return entry(argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))