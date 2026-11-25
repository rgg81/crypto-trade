"""Read durable admission and clock metadata without running qualification or inference."""

from __future__ import annotations

import json
import sqlite3

from .paths import private_root
from .policy import ENGINE_POLICY


def research_status(release):
    root = private_root(release.root, synthetic=release.synthetic)
    database = root / "research.sqlite"
    requests, clocks, rounds = set(), [], []
    unresolved = 0
    if database.exists():
        private_root(database, synthetic=release.synthetic)
        with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
            rows = db.execute(
                "SELECT team,number,seconds,running,main,closed FROM rounds"
            ).fetchall()
            rounds = [
                dict(
                    team=t,
                    round=n,
                    charged_seconds=s,
                    clock_open=r is not None,
                    main=m,
                    closed=bool(c),
                )
                for t, n, s, r, m, c in rows
            ]
            clocks = [dict(team=t, round=n) for t, n, _, r, _, _ in rows if r is not None]
            requests = set(db.execute("SELECT id,team,round FROM requests"))
            unresolved = db.execute("SELECT count(*) FROM requests WHERE used IS NULL").fetchone()[
                0
            ]
    admissions = []
    folder = root / "admissions"
    if folder.exists():
        for path in sorted(folder.glob("*.json")):
            private_root(path, synthetic=release.synthetic)
            value = json.loads(path.read_text())
            provider = value.get("provider", {})
            if (
                value.get("schema") != "top40-v11-admission-v1"
                or value.get("classification") != "actual_executed"
                or value.get("release") != release.identity
                or value.get("team") not in ENGINE_POLICY.teams
                or provider.get("transport_classification") != "actual_provider_transport"
                or (provider.get("request_id"), value.get("team"), value.get("round"))
                not in requests
                or value.get("remaining_seconds", 0) <= 0
            ):
                raise ValueError("admission metadata lacks its original provider/budget evidence")
            admissions.append(value)
    return dict(
        runtime_status_observed=True,
        research_started=bool(admissions),
        release=release.identity,
        admissions=admissions,
        rounds=rounds,
        open_research_clocks=clocks,
        unknown_or_unsettled_requests=unresolved,
        services_armed=None,
    )
