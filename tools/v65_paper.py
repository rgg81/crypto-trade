"""V65's catchup on paper: every team's book, the references and the final book. No real orders.

    uv run python tools/v65_paper.py start                 # once, after the holdout; then commit
    taskset -c 19 uv run python tools/v65_paper.py cycle   # the timer (tournament/top40-v65/desk)
    uv run python tools/v65_paper.py status

A book is decided on data up to Monday 00:00 and trades at 03:00. The live store has the week's coin
list by about 02:13, so the Monday run writes the decision down before its price exists. Every run
replays the whole catchup in the holdout's engine and must make each earlier decision again.
"""

from __future__ import annotations

import dataclasses
import fcntl
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import run_v65_field as field
import v65_holdout as holdout

from crypto_trade.tournament.v9 import engine
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.policy import POLICY, BookLimits, StrategyRuntime
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v65 import design, verdict

FIXED = holdout.HOME / "catchup.json"
OUT = design.ROOT / "state/top40v65/paper"
STALE = pd.Timedelta(hours=6)


def first_monday(now: pd.Timestamp, earliest: str) -> pd.Timestamp:
    """The next Monday 00:00 that has not begun: a catchup is never backdated."""

    monday = now.normalize() + pd.Timedelta(days=7 - now.weekday())
    return max(monday, pd.Timestamp(earliest))


def start() -> None:
    if FIXED.exists():
        raise SystemExit("the catchup is already fixed")
    fixed = json.loads((holdout.HOME / "holdout.json").read_text())
    graded = {path.stem for path in holdout.OUT.glob("*.json")}
    if missing := set(holdout.books(fixed)) - graded:
        raise SystemExit(f"the holdout is not finished: {sorted(missing)}")
    weights = holdout.final_weights()
    if not weights:
        raise SystemExit("no book advanced: the edition ends without a final book")
    earliest = design.load()["calendar"]["catchup"]["earliest_start"]
    first = first_monday(pd.Timestamp.now(tz="UTC"), earliest)
    atomic_json(FIXED, {"start": first.isoformat(), "weights": weights, "kit": fixed["kit"]})
    print(f"starts {first}, final book {weights}. Commit {FIXED}.")


def usable_end(store: CausalStore) -> pd.Timestamp:
    """The last closed hour, or Monday 00:00 while that week's coin list is not in the store.

    The store has Monday's first hours before the list. A book asked then sees no coins at all.
    """

    monday = store.end.normalize() - pd.Timedelta(days=store.end.weekday())
    if monday < store.end and not store.membership(monday):
        return monday
    return store.end


def replay(book: tuple, store: CausalStore, value: dict, first: pd.Timestamp, end: pd.Timestamp):
    """What ``exam.exam`` runs, but up to any hour: that one takes whole days only."""

    source, kit, configuration = book
    rules, data_start = value["engine"], pd.Timestamp(value["calendar"]["data_start"])
    return run_coupled(
        source,
        store,
        start=first,
        end=end,
        worker=WorkerSpec(
            design.ROOT / ".venv/bin/python",
            kit,
            "bwrap",
            cpus=(19,),
            configuration=configuration,
            sdk_package="t62sdk",
        ),
        cost_multiplier=rules["cost_multiplier"],
        training_start=data_start,
        warmup_start=data_start,
        horizon_days=rules["label_horizon_days"],
        refit_weeks=rules["refit_weeks"],
        config=engine.EngineConfig(**rules["config"]),
        policy=dataclasses.replace(
            POLICY,
            limits=BookLimits(**rules["book_limits"]),
            runtime=StrategyRuntime(**rules["strategy_runtime"]),
        ),
    )


def record(name: str, weeks, known: dict, now: pd.Timestamp, delay: pd.Timedelta) -> list[dict]:
    """The decisions of ``name`` not written down yet. An earlier one that changed is our bug."""

    new = []
    for week in weeks:
        when = week.decision_time.isoformat()
        book = None
        if week.book is not None:
            book = [[p.symbol, p.weight, p.stop] for p in week.book.positions]
        made = {"book": name, "week": when, "status": week.status, "positions": book}
        if old := known.get((name, when)):
            if any(old[key] != made[key] for key in made):
                raise ValueError(f"{name} decided {when} differently in the replay")
            continue
        in_time = now < week.decision_time + delay
        if in_time and week.status != "valid":
            # A busy computer can cause this too. The retry before 03:00 settles it.
            raise ValueError(f"{name} has no valid book for {when} yet: {week.detail}")
        new.append(made | {"recorded": now.isoformat(), "before_trade": in_time})
    return new


def measure(equity: pd.Series, first: pd.Timestamp, end: pd.Timestamp) -> dict:
    """Of hourly equity that started at 1."""

    peak = np.maximum.accumulate(np.r_[1.0, equity.to_numpy()])[1:]
    return {
        "equity": float(equity.iloc[-1]),
        "drawdown": float((1 - equity.to_numpy() / peak).max()),
        "daily": engine._daily_returns(equity, 1.0, first, end).tolist(),
    }


def frozen_books(plan: dict) -> dict:
    """All books but the random ones, exactly as fixed before the holdout."""

    if changed := design.changed_since_freeze():
        raise SystemExit(f"changed after the rules were frozen: {changed}")
    if plan["kit"] != field.kit_hash():
        raise SystemExit("the kit changed after the books were fixed")
    fixed = json.loads((holdout.HOME / "holdout.json").read_text())
    return {n: b for n, b in holdout.books(fixed).items() if not n.startswith("random")}


def cycle(store: CausalStore, plan: dict, books: dict, out: Path) -> list[str]:
    """Replay every book to the last closed hour, write new decisions down, then the results.

    Returns what went wrong. A book with a problem keeps its last good result and stops no other.
    """

    value = design.load()
    first, end = pd.Timestamp(plan["start"]), usable_end(store)
    if end <= first:
        print(f"nothing to do: the catchup starts {first}, the data ends {end}")
        return []
    ledger, path, weights = out / "decisions.jsonl", out / "status.json", plan["weights"]
    ledger.touch()
    known = {(r["book"], r["week"]): r for r in map(json.loads, ledger.read_text().splitlines())}
    results = json.loads(path.read_text())["books"] if path.exists() else {}
    config = value["engine"]["config"]
    delay = pd.Timedelta(hours=config["execution_delay_hours"])
    hourly, problems = {}, []
    # Members first: on a Monday the clock runs.
    for name in sorted(books, key=lambda name: name not in weights):
        try:
            run = replay(books[name], store, value, first, end)
            new = record(name, run.stream.weeks, known, pd.Timestamp.now(tz="UTC"), delay)
            equity = run.simulation.hourly_equity / config["initial_equity"]
            result = measure(equity, first, end)
            earlier = results.get(name, {}).get("daily", [])
            if result["daily"][: len(earlier)] != earlier:
                raise ValueError(f"the replay changed {name}'s earlier returns")
        except Exception as error:
            problems.append(f"{name}: {error}")
            continue
        with ledger.open("a") as handle:
            handle.writelines(json.dumps(line) + "\n" for line in new)
        invalid = any(week.status != "valid" for week in run.stream.weeks)
        halted = run.simulation.final_state.halted
        why = "invalid book" if invalid else "15% drawdown" if halted else None
        results[name] = result | {"through": end.isoformat(), "stopped": why}
        hourly[name] = equity
    final = json.loads(path.read_text())["final"] if path.exists() else None
    if set(weights) <= set(hourly):
        # Each member trades its own share of the money; shares are never moved between them.
        final = measure(sum(w * hourly[name] for name, w in weights.items()), first, end)
        daily = pd.Series(final["daily"], dtype=float)
        final["state"] = verdict.catchup(
            daily, halted=final["drawdown"] >= verdict.MAXIMUM_DRAWDOWN
        )
        final["through"] = end.isoformat()
    at = pd.Timestamp.now(tz="UTC")
    if at - store.end > STALE:
        problems.append(f"the live store is behind: it ends {store.end}")
    atomic_json(
        path, {"at": at.isoformat(), "problems": problems, "final": final, "books": results}
    )
    return problems


def status(plan: dict, out: Path) -> None:
    now = json.loads((out / "status.json").read_text())
    decisions = [json.loads(line) for line in (out / "decisions.jsonl").read_text().splitlines()]
    print(f"Catchup since {plan['start'][:10]}, last run {now['at'][:16]} UTC")
    print("| Book | Share | Return | Sharpe | Drawdown | Decided before the trade | Stopped |")
    print("|---|---|---|---|---|---|---|")
    rows = {"**final book**": now["final"]} if now["final"] else {}
    rows |= dict(sorted(now["books"].items(), key=lambda item: -item[1]["equity"]))
    for name, r in rows.items():
        made = [d["before_trade"] for d in decisions if d["book"] == name]
        share = f"{plan['weights'][name]:.0%}" if name in plan["weights"] else ""
        daily = pd.Series(r["daily"], dtype=float)
        sharpe = f"{verdict.sharpe(daily):+.2f}" if len(daily) > 1 else "-"
        print(
            f"| {name} | {share} | {r['equity'] - 1:+.2%} | {sharpe} | {r['drawdown']:.1%} | "
            f"{f'{sum(made)} of {len(made)}' if made else ''} | "
            f"{r.get('state') or r['stopped'] or ''} |"
        )
    for problem in now["problems"]:
        print("PROBLEM", problem)


def main() -> None:
    if sys.argv[1] == "start":
        return start()
    plan = json.loads(FIXED.read_text())
    if sys.argv[1] == "status":
        return status(plan, OUT)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        store = CausalStore.open(holdout.LIVE, verify="appendlog")
        if problems := cycle(store, plan, frozen_books(plan), OUT):
            raise SystemExit("\n".join(problems))


if __name__ == "__main__":
    main()
