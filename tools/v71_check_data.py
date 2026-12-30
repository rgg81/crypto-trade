"""V68 step 2 — data acceptance, READ-ONLY on the shared repository.

Opens the two V67-line generations by id (spot 914743c3..., futures aecb2a5a...), prints what the
engine's own accessors see (never manifest hashes alone — V16 law), recomputes the graded first
weeks from the rule instead of copying V67's dates, and checks every V68 calendar part against the
real bars. Writes nothing except tournament/top40-v71/data-<market>.json once --accept is given.

taskset -c 17 OMP_NUM_THREADS=1 uv run python tools/v71_check_data.py [--accept]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.store import CausalStore

ROOT = Path(__file__).resolve().parents[1]
HOME = ROOT / "tournament/top40-v71"

# Ids as V67 published them; V68 reuses both by reference (same price origin 2017-09-01 spot,
# same tape end 2026-12-28) and RE-VERIFIES by the engine's accessors — never by trust.
IDS = {
    "spot": "914743c36485d6983c296bd30d73964572eaaf2a52ad51ffa15d0b1fa816f400",
    "futures": "aecb2a5ac3a864adea7e8ff053ce849b9516c0448931fedc29051ad11e3af05b",
}
MARKET = {"spot": "spot", "futures": "futures", "holdout": "futures", "catchup": "futures"}
MIN_HISTORY_DAYS = 90  # engine.universe_rule.minimum_history_days in the draft design
FULL_WEEK = 40


def first_full_week(store: CausalStore) -> tuple[pd.Timestamp, int]:
    """First graded week from the RULE: the first week whose 40-coin list is complete.

    The 90-day per-coin history minimum is enforced by the universe rule that built the
    membership table (engine.universe_rule.minimum_history_days); the graded start is the
    first week with all 40 names — recomputed here, never copied from V67's dates.
    """

    sizes = store.raw_table("membership").groupby("week").size()
    for week, size in sizes.items():
        if size >= FULL_WEEK:
            return week, int(size)
    raise SystemExit("no week satisfies the 40-coin rule — data step must not freeze")


def main() -> None:
    accept = "--accept" in sys.argv
    draft = json.loads((HOME / "design-draft.json").read_text())
    calendar = draft["calendar"]
    ok = True
    for market, identity in IDS.items():
        store = CausalStore.open(repo.generations_root() / identity, verify=True)
        print(f"== {market} {identity[:12]}: {store.start} .. {store.end}, {len(store.symbols)} coins")
        membership = store.raw_table("membership")
        sizes = membership.groupby("week").size()
        for part, period in calendar.items():
            if part not in MARKET or MARKET[part] != market:
                continue
            start, end = pd.Timestamp(period["start"]), pd.Timestamp(period["end"])
            weeks = pd.date_range(start, end, freq="W-MON", inclusive="left")
            found = sizes.reindex(weeks, fill_value=0)
            covers = store.start <= start and store.end >= end - pd.Timedelta(days=1)
            status = "OK " if covers and found.min() >= FULL_WEEK else "BAD"
            ok = ok and status == "OK "
            print(
                f"  {status} {part}: {len(weeks)} weeks {start.date()}..{end.date()}, "
                f"{found.min()}..{found.max()} coins/week, coverage {covers}"
            )
        week, why = first_full_week(store)
        print(f"  first full week by rule: {week.date()} ({why})")
        # V71: only the spot start follows the first-full-week rule; the futures start follows
        # the sealed windows (holdout end + maturity gap), which is the whole point.
        graded = [p for p, per in calendar.items()
                  if isinstance(per, dict) and p == "spot" and MARKET.get(p) == market]
        if graded and calendar[graded[0]]["start"] != pd.Timestamp(week).strftime("%Y-%m-%dT00:00:00Z"):
            print(f"  NOTE draft grades from {calendar[graded[0]]['start']}, rule says {week.date()}")
    if accept and ok:
        for market, identity in IDS.items():
            atomic_json(HOME / f"data-{market}.json", identity)
        print("accepted: data-spot.json + data-futures.json written (reuse by reference)")
    print("RESULT", "OK" if ok else "VIOLATIONS — do not freeze")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
