"""V66's paper desk: teams 01 and 02, half of the money each. No real orders.

    uv run python tools/v66_paper.py start                 # once; then commit
    taskset -c 19 uv run python tools/v66_paper.py cycle   # the timer (tournament/top40-v66/desk)
    uv run python tools/v66_paper.py status

Roberto chose these two on 2026-12-28, after the tests, instead of the final book. The desk runs on
Mondays at 04:30 UTC, after the other desks. A book sees data up to Monday 00:00 and trades at
03:00, so a decision is written down after its price exists: the engine, not the clock, keeps that
price from the book. Every run replays from the first Monday and must repeat every earlier decision
and return.
"""

from __future__ import annotations

import fcntl
import json
import sys
from pathlib import Path

import pandas as pd
import v65_paper as shared
import v66_tests
from v66_build_data import LIVE

from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v66 import design, verdict

TEAMS = ("team-01", "team-02")
FIXED = design.HOME / "paper.json"
OUT = design.ROOT / "state/top40v66/paper"


def start() -> None:
    if FIXED.exists():
        raise SystemExit("the desk has already started")
    earliest = design.load()["calendar"]["catchup"]["earliest_start"]
    first = shared.first_monday(pd.Timestamp.now(tz="UTC"), earliest)
    atomic_json(FIXED, {"start": first.isoformat(), "teams": TEAMS})
    print(f"starts {first}. Commit {FIXED}.")


def account(book: tuple, store: CausalStore, first, end, earlier: dict | None):
    """One team's account since ``first``, and its hourly equity starting at 1."""

    value = design.load()
    run = shared.replay(book, store, value, first, end)
    # A busy computer can cause this too, so it is a problem to look at and never a cash week.
    if bad := [week for week in run.stream.weeks if week.status != "valid"]:
        raise ValueError(f"no valid book for {bad[0].decision_time}: {bad[0].detail}")
    equity = run.simulation.hourly_equity / value["engine"]["config"]["initial_equity"]
    found = shared.measure(equity, first, end) | {
        "stopped": run.simulation.final_state.halted,
        "weeks": {
            week.decision_time.isoformat(): [
                [p.symbol, p.weight, p.stop] for p in week.book.positions
            ]
            for week in run.stream.weeks
        },
    }
    if earlier:
        if any(found["weeks"].get(week) != made for week, made in earlier["weeks"].items()):
            raise ValueError("the replay changed an earlier decision")
        if found["daily"][: len(earlier["daily"])] != earlier["daily"]:
            raise ValueError("the replay changed earlier returns")
    return found, equity


def cycle(store: CausalStore, first: pd.Timestamp, books: dict, out: Path) -> list[str]:
    """Bring every account to the last closed hour. After a problem the last good results stay."""

    end, path = shared.usable_end(store), out / "status.json"
    if end <= first:
        print(f"nothing to do: the desk starts {first}, the data ends {end}")
        return []
    results = json.loads(path.read_text()) if path.exists() else {"accounts": {}, "both": None}
    hourly, problems = {}, []
    for name, book in books.items():
        try:
            found, hourly[name] = account(book, store, first, end, results["accounts"].get(name))
            results["accounts"][name] = found | {"through": end.isoformat()}
        except Exception as error:
            problems.append(f"{name}: {error}")
    if len(hourly) == len(books):
        both = sum(hourly.values()) / len(hourly)
        results["both"] = shared.measure(both, first, end) | {"through": end.isoformat()}
    now = pd.Timestamp.now(tz="UTC")
    if now - store.end > shared.STALE:
        problems.append(f"the live store is behind: it ends {store.end}")
    atomic_json(path, results | {"at": now.isoformat(), "problems": problems})
    return problems


def status(first: pd.Timestamp, out: Path) -> None:
    if not (out / "status.json").exists():
        return print(f"no results yet: the desk starts on {first.date()}")
    now = json.loads((out / "status.json").read_text())
    print(f"V66 on paper since {first.date()}, last run {now['at'][:16]} UTC")
    print("| Account | Return | Sharpe | Drawdown | Weeks | Data until | |")
    print("|---|---|---|---|---|---|---|")
    for name, r in (now["accounts"] | {"half each": now["both"]}).items():
        if r is None:
            continue
        daily = pd.Series(r["daily"], dtype=float)
        sharpe = f"{verdict.sharpe(daily):+.2f}" if len(daily) > 1 else "-"
        stopped = "stopped at 15% drawdown" if r.get("stopped") else ""
        print(
            f"| {name} | {r['equity'] - 1:+.2%} | {sharpe} | {r['drawdown']:.1%} | "
            f"{len(r.get('weeks', ())) or ''} | {r['through'][:16]} | {stopped} |"
        )
    for problem in now["problems"]:
        print("PROBLEM", problem)


def main() -> None:
    if sys.argv[1] == "start":
        return start()
    plan = json.loads(FIXED.read_text())
    first = pd.Timestamp(plan["start"])
    if sys.argv[1] == "status":
        return status(first, OUT)
    if changed := design.changed_since_freeze():
        raise SystemExit(f"changed after the rules were frozen: {changed}")
    fixed = v66_tests.entered()
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        store = CausalStore.open(LIVE, verify="appendlog")
        if problems := cycle(store, first, {name: fixed[name] for name in plan["teams"]}, OUT):
            raise SystemExit("\n".join(problems))


if __name__ == "__main__":
    main()
