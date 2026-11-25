#!/usr/bin/env python3
"""Grant the per-team research authorizations for a frozen V27 release.

Each record binds the release identity and the team to the exact actions the edition's gates
check (qualification routes, research rounds, recovery). The digest is the canonical hash of the
record body excluding the sha256 field, matching the organizer authorization format.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crypto_trade.tournament.v27.release import load_release
from crypto_trade.tournament.v27.runtime import ROOT

ACTIONS = [
    "qualify_v14_calibration_{team}",
    "qualify_v14_data_{team}",
    "qualify_v14_independent_review_{team}",
    "qualify_v14_paper_route_{team}",
    "qualify_v14_provider_{team}",
    "qualify_v14_review_{team}",
    "qualify_v14_software_{team}",
    "recover_v14_original_operation",
    "run_v14_research_{team}",
    "start_v14_research",
    "start_v14_research_round_1",
    "start_v14_research_round_2",
    "start_v14_research_round_3",
]


def main() -> int:
    release = load_release(Path(sys.argv[1]))
    out = ROOT / "tournament/top40-v27/private/authorizations"
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    granted_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    teams = [a["team"] for a in release.design["roster"]["assignments"]]
    for team in teams:
        body = dict(
            actions=[a.format(team=team) for a in ACTIONS],
            granted_at=granted_at,
            release=release.identity,
            schema="top40-v27-authorization-v1",
            team=team,
        )
        canon = json.dumps(body, sort_keys=True, separators=(",", ":"))
        record = dict(body, sha256=hashlib.sha256(canon.encode()).hexdigest())
        path = out / f"{team}-auth.json"
        if path.exists():
            raise SystemExit(f"{path} already exists; authorizations are write-once")
        path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        path.chmod(0o400)
    print(json.dumps(dict(release=release.identity, teams=len(teams), granted_at=granted_at,
                          directory=str(out)), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())