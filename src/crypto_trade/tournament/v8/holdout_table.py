"""The holdout decision table: what the user decides the desks from (spec §9; plan Task 32).
Organizer-only: never in a team's kit (``kit_build.EXCLUDED``); finals code, bound by A2.

Built from a release (``sealed.release``'s ``release.json``) alone. Every finalist is one row with
its IS and holdout numbers side by side -- the same keys on both sides (``SIDE_KEYS``): tier and
why, the 2x Sharpe and the ranking's tie-breakers (worst-fold 2x Sharpe, 2x max drawdown), the 1x
Sharpe with the CAGR beside it, the 1x drawdown, the positive folds and every fold's Sharpe, the
BTC regime cells, the bootstrap Sharpe CI, the DSR, the stop statistics and the invalid-week
fraction -- then the twin's verdict, the holdout correlations with every other finalist, and the
IS-versus-holdout divergence: holdout minus IS 2x Sharpe, flagged above the release's
``divergence_sharpe`` (``POLICY.scoring.divergence_sharpe``; R-HINDSIGHT-RESIDUAL). The reference
books and BTC follow, each with its IS row from the final ranking beside its holdout row.

:func:`table_packet` is the table as the strict-JSON packet a decision cites by sha256
(``decide.packet_sha256``; ``top40v8_decide.py record --packet-sha256``).
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import pandas as pd

from crypto_trade.tournament.v8.simulation import strict_json

TABLE_SCHEMA = "top40-v8-holdout-table-v1"
SIDE_KEYS = (
    "tier",
    "reason",
    "sharpe_2x",
    "worst_fold_2x",
    "max_dd_2x",
    "sharpe_1x",
    "cagr_1x",
    "max_dd_1x",
    "positive_folds",
    "fold_sharpes_1x",
    "regime_cells",
    "sharpe_ci_1x",
    "dsr",
    "stops",
    "invalid_fraction",
)
TABLE_COLUMNS = (
    "name",
    "kind",
    "holdout_position",
    "top",
    *(f"is_{key}" for key in SIDE_KEYS),
    *(f"holdout_{key}" for key in SIDE_KEYS),
    "holdout_twin_passed",
    "correlations",
    "divergence_sharpe_2x",
    "divergence_flag",
)


def decision_table(release_path: Path) -> pd.DataFrame:
    """The user's table (spec §9) from a release: every finalist with IS and holdout side by side
    (``TABLE_COLUMNS``), then the reference and BTC rows. ``correlations`` maps each other
    finalist to the holdout pair's ``{"cosine", "rho"}``; ``divergence_sharpe_2x`` is the holdout
    minus the IS 2x Sharpe, flagged above the release's ``divergence_sharpe``."""

    body = json.loads(Path(release_path).read_text(encoding="utf-8"))
    threshold = float(body["divergence_sharpe"])
    pairs = body.get("pairs") or []
    rows = []
    for item in body["finalists"]:
        before, holdout = item["is"], item["holdout"]
        divergence = None
        if holdout.get("sharpe_2x") is not None and before.get("sharpe_2x") is not None:
            divergence = float(holdout["sharpe_2x"]) - float(before["sharpe_2x"])
        rows.append(
            {
                "name": item["team"],
                "kind": "finalist",
                "holdout_position": item["holdout_position"],
                "top": bool(item["top"]),
                **{f"is_{key}": before.get(key) for key in SIDE_KEYS},
                **{f"holdout_{key}": holdout.get(key) for key in SIDE_KEYS},
                "holdout_twin_passed": (holdout.get("twin") or {}).get("passed"),
                "correlations": {
                    (pair["b"] if pair["a"] == item["team"] else pair["a"]): {
                        "cosine": pair.get("cosine"),
                        "rho": pair.get("rho"),
                    }
                    for pair in pairs
                    if item["team"] in (pair["a"], pair["b"])
                },
                "divergence_sharpe_2x": divergence,
                "divergence_flag": divergence is not None and divergence > threshold,
            }
        )
    is_references = {row["name"]: row for row in body["references"].get("is") or []}
    for row in body["references"]["holdout"]:
        before = is_references.get(row["name"]) or {}
        rows.append(
            {
                "name": row["name"],
                "kind": row["kind"],
                **{f"is_{key}": before.get(key) for key in SIDE_KEYS},
                **{f"holdout_{key}": row.get(key) for key in SIDE_KEYS},
                "divergence_flag": False,
            }
        )
    return pd.DataFrame(rows, columns=list(TABLE_COLUMNS))


def table_packet(release_path: Path) -> dict[str, Any]:
    """The decision table as the strict-JSON packet a decision cites (its sha256:
    ``decide.packet_sha256``): the release's digest, the rule, the top, the rows."""

    data = Path(release_path).read_bytes()
    body = json.loads(data)
    table = decision_table(release_path)
    rows = [{column: row[column] for column in TABLE_COLUMNS} for _, row in table.iterrows()]
    return strict_json(
        {
            "schema": TABLE_SCHEMA,
            "release_sha256": hashlib.sha256(data).hexdigest(),
            "rule": body["rule"],
            "top": body["top"],
            "secret_start": body["secret_start"],
            "twin_shift_weeks": body["twin_shift_weeks"],
            "rows": [{k: (None if _is_nan(v) else v) for k, v in row.items()} for row in rows],
        }
    )  # type: ignore[return-value]


def _is_nan(value: object) -> bool:
    return isinstance(value, float) and math.isnan(value)


__all__ = ["SIDE_KEYS", "TABLE_COLUMNS", "TABLE_SCHEMA", "decision_table", "table_packet"]
