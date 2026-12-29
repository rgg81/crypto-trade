"""V68 step 5b — the sealed verdict: holdout picks, catchup tests the one final book.

Every sealed replay runs ONCE. The result is cached under state/top40v68/sealed/ and appended to
SEALED.json (team, round, part, times, book and design hashes); re-running this tool reads the
cache and never replays a sealed part twice. Nothing here changes a decision rule.

    taskset -c 17,18 OMP_NUM_THREADS=1 uv run python tools/v68_verdict.py
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v68 import design, exam, feedback, verdict

ROOT = design.ROOT
HOME = design.HOME
KIT = design.HOME / "kit"
FIELD = ROOT / "state/top40v68/field"
SEALED = ROOT / "state/top40v68/sealed"
LEDGER = ROOT / "state/top40v68/SEALED.json"
PARTS = ("holdout", "catchup")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def ledger(entry: dict) -> None:
    history = json.loads(LEDGER.read_text()) if LEDGER.exists() else []
    history.append(entry)
    LEDGER.write_text(json.dumps(history, indent=1) + "\n")


def replay_once(store: "CausalStore", team: str, part: str, source: Path,
                configuration: dict) -> dict:  # fmt: skip
    """One sealed replay of one book; the cache makes the second call free."""

    folder = SEALED / part
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{team}.json"
    if path.exists():
        found = json.loads(path.read_text())
        found["equity"] = pd.read_parquet(path.with_suffix(".parquet"))["equity"]
        return found
    period = design.load()["calendar"][part]
    result = exam.replay(source, KIT, configuration, store, design.load(), part)
    result["equity"].to_frame("equity").to_parquet(path.with_suffix(".parquet"))
    plain = {k: result[k] for k in ("safety", "errors") if k in result}
    plain |= {"daily": result["daily"].tolist(), "day0": str(result["daily"].index[0])}
    path.write_text(json.dumps(plain, indent=1, default=str) + "\n")
    ledger(
        dict(at=str(pd.Timestamp.now("UTC").floor("s")), team=team, part=part,
             design=sha(HOME / "design.json"), book=sha(source))
    )
    return result


def entered() -> dict[str, tuple[int, Path, dict]]:
    """Each team's entered book: its own final.json, else its last round with a valid replay."""

    found = {}
    for lane in sorted(FIELD.iterdir()):
        if not (lane / "ideas.json").exists() and lane.name == "ideas.json":
            continue
        team = lane.name
        if not team.startswith("team-"):
            continue
        rounds = {}
        for record in sorted(lane.glob("r[0-9]")):
            result = json.loads((record / "result.json").read_text())
            if result["valid"]:
                rounds[int(result["round"])] = record
        choice = lane / f"r{max(rounds)}/final.json"
        number = max(rounds)
        for n in sorted(rounds, reverse=True):
            if (lane / f"r{n}" / "final.json").exists():
                number = n
                break
        book = rounds[number] / "book" / "strategy.py"
        configuration = json.loads((rounds[number] / "configuration.json").read_text())
        found[team] = (number, book, configuration)
    return found


def main() -> None:
    settings = design.load()
    stores = {part: exam.store(design.MARKET[part]) for part in PARTS}
    periods = {part: design.interval(settings["calendar"][part]) for part in PARTS}
    averages = {
        part: exam.average(stores[part], settings["calendar"][part]) for part in PARTS
    }
    books = entered()
    print("entered:", {t: n for t, (n, _, _) in books.items()}, flush=True)

    def one_sided(part: str, book: str) -> float:
        side = ROOT / "tournament/top40-v68/controls"
        result = exam.replay(side / "strategy.py", KIT, {"book": book, "seed": 0}, stores[part],
                            settings, part)
        ledger(dict(at=str(pd.Timestamp.now("UTC").floor("s")), team=f"control-{book}",
                    part=part, design=sha(HOME / "design.json"),
                    book=sha(side / "strategy.py")))
        return verdict.unique(exam.daily(result["equity"], settings["calendar"][part]),
                              averages[part])

    baseline = max(one_sided("holdout", "short"), one_sided("holdout", "long"))
    print(f"one-sided baseline (holdout, best of long/short): {baseline:+.3f}", flush=True)

    results, volatility, dailies = {}, {}, {}
    for team, (number, book, configuration) in books.items():
        sealed = {part: replay_once(stores[part], team, part, book, configuration)
                  for part in PARTS}
        daily = {}
        for part in PARTS:
            equity = pd.read_parquet(SEALED / part / f"{team}.parquet")["equity"]
            daily[part] = exam.daily(equity, settings["calendar"][part])
        dailies[team] = daily
        safety = json.loads((SEALED / "holdout" / f"{team}.json").read_text())["safety"]
        results[team] = verdict.joins(daily["holdout"], averages["holdout"], safety, baseline)
        visible = json.loads((FIELD / team / f"r{number}" / "result.json").read_text())
        futures = pd.Series(visible["markets"]["futures"]["daily"])
        volatility[team] = verdict.visible_volatility(futures)
        print(team, results[team], f"visible vol {volatility[team]:.1%}", flush=True)

    shares = verdict.final_book(results, volatility)
    print("members:", shares, flush=True)

    def combined(part: str) -> pd.Series:
        return verdict.combine(
            {t: pd.read_parquet(SEALED / part / f"{t}.parquet")["equity"] for t in shares}, shares
        )

    plain = np.column_stack([dailies[t]["holdout"].to_numpy() for t in books])
    own = np.column_stack([
        verdict.beyond_market(dailies[t]["holdout"], averages["holdout"]).to_numpy()
        for t in books
    ])
    luck_block = settings["luck"]
    days = len(averages["holdout"])
    line = verdict.line_of_luck(plain[:days], own[:days], days, **luck_block)
    print(f"line of luck (t, {luck_block['tournaments']} tournaments): {line:+.2f}", flush=True)

    out = {"entered": {t: n for t, (n, _, _) in books.items()},
           "baseline_unique": baseline, "line_of_luck": line,
           "teams": {t: r | {"volatility": volatility[t]} for t, r in results.items()},
           "shares": shares}
    if shares:
        equity = {part: combined(part) for part in PARTS}
        daily = {part: exam.daily(equity[part], settings["calendar"][part]) for part in PARTS}
        pooled = sum(shares[t] * pd.Series(
            json.loads((FIELD / t / f"r{books[t][0]}/result.json").read_text())
            ["markets"]["futures"]["daily"]) for t in shares)
        proof = verdict.proof(
            (equity["holdout"], daily["holdout"], averages["holdout"]),
            (equity["catchup"], daily["catchup"], averages["catchup"]),
            volatility=verdict.visible_volatility(pooled), luck=line,
        )
        out["final_book"] = proof
        print(json.dumps(proof, indent=1), flush=True)
    atomic = ROOT / "state/top40v68/verdict.json"
    atomic.write_text(json.dumps(out, indent=1, default=str) + "\n")
    print("written", atomic)


if __name__ == "__main__":
    main()
