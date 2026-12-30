"""V68's hidden periods: the holdout chooses the final book, the catchup tests it once.

    P=".venv/bin/python tools/v71_tests.py"
    $P enter                                    # after the field; then commit
    taskset -c 17 $P run holdout 0 2 & taskset -c 19 $P run holdout 1 2
    $P choose                                   # writes final.json; then commit
    taskset -c 17 $P run catchup 0 2 & taskset -c 19 $P run catchup 1 2
    $P verdict                                  # writes proof.json
    $P table

``run`` replays every book once, keeps the result and resumes if interrupted; "0 2" is the first of
two halves. It refuses to start while anything is uncommitted, and the catchup without final.json.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import run_v71_field as field

from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v71 import design, exam, verdict

HOME = design.HOME
OUT = field.STATE / "tests"
RANDOM = [f"random-{n:02d}" for n in range(1, 21)]


def read(path: Path):
    return json.loads(path.read_text())


def enter(home: Path = HOME) -> None:
    """Copy each team's chosen book into the repository. This fixes what the tests will run."""

    path = home / "entries.json"
    if path.exists():
        raise SystemExit("the books are already fixed")
    rounds, books = design.load()["field"]["rounds"], {}
    ideas = read(field.STATE / "field/ideas.json")
    for team in field.TEAMS:
        folder = field.STATE / "field" / team
        results = {n: folder / f"r{n}/result.json" for n in range(1, rounds + 1)}
        if missing := [n for n, result in results.items() if not result.exists()]:
            raise SystemExit(f"{team} has not finished rounds {missing}")
        choice = folder / f"r{rounds}/final.json"
        try:
            chosen = read(choice) if choice.exists() else None
        except ValueError:
            chosen = None
        number = field.final_round({n: read(p)["valid"] for n, p in results.items()}, chosen)
        if number is None:
            continue
        source = folder / f"r{number}/book/strategy.py"
        (home / "entries" / team).mkdir(parents=True, exist_ok=True)
        for file in (source, *(folder / f"r{number}/{n}" for n in ("NOTES.md", "result.json"))):
            if file.exists():
                shutil.copyfile(file, home / "entries" / team / file.name)
        books[team] = {
            "idea": ideas[team],
            "round": number,
            "chosen_by_team": isinstance(chosen, dict) and chosen.get("round") == number,
            "strategy_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "configuration": read(folder / f"r{number}/configuration.json"),
        }
    atomic_json(path, {"kit": field.kit_hash(), "books": books})
    print(f"{len(books)} books fixed. Commit {home} before the tests.")


def entered(home: Path = HOME) -> dict[str, tuple]:
    """``{team: (strategy, configuration)}``, exactly as fixed after the field."""

    fixed, found = read(home / "entries.json"), {}
    if fixed["kit"] != field.kit_hash():
        raise SystemExit("the kit changed after the books were fixed")
    for team, entry in fixed["books"].items():
        source = home / "entries" / team / "strategy.py"
        if hashlib.sha256(source.read_bytes()).hexdigest() != entry["strategy_sha256"]:
            raise SystemExit(f"{team}'s book changed after it was fixed")
        found[team] = (source, entry["configuration"])
    return found


def controls() -> dict[str, tuple]:
    books = {name: {"book": name} for name in field.REFERENCES}
    books |= {name: {"book": "random", "seed": int(name[-2:])} for name in RANDOM}
    return {name: (field.CONTROLS, configuration) for name, configuration in books.items()}


def committed() -> None:
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--", "tournament/top40-v71", "tools", "src"],
        capture_output=True, text=True, check=True, cwd=design.ROOT,
    ).stdout  # fmt: skip
    if changed:
        raise SystemExit(f"commit first, so that nothing can change after a look:\n{changed}")
    if changed := design.changed_since_freeze():
        raise SystemExit(f"changed after the rules were frozen: {changed}")


class Period:
    """The replays of one hidden period, each made once and kept."""

    def __init__(self, part: str, out: Path = OUT, value: dict | None = None):
        self.part, self.out, self.design = part, out / part, value or design.load()
        self.period = self.design["calendar"][part]
        self.market = exam.store(design.MARKET[part])
        self.average = exam.average(self.market, self.period)

    def run(self, name: str, book: tuple) -> None:
        path = self.out / f"{name}.json"
        if path.exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        found = exam.replay(book[0], field.KIT, book[1], self.market, self.design, self.part)
        found["equity"].rename("equity").to_frame().to_parquet(path.with_suffix(".parquet"))
        atomic_json(path, {key: found[key] for key in ("errors", "safety", "report")})

    def equity(self, name: str) -> pd.Series:
        return pd.read_parquet(self.out / f"{name}.parquet")["equity"]

    def daily(self, equity: pd.Series) -> pd.Series:
        return exam.daily(equity, self.period)

    def joins(self, name: str, always_short: float = -np.inf) -> dict:
        safety = read(self.out / f"{name}.json")["safety"]
        return verdict.joins(self.daily(self.equity(name)), self.average, safety, always_short)

    def combined(self, shares: dict[str, float]) -> tuple[pd.Series, pd.Series, pd.Series]:
        """The final book's hourly equity and daily returns, and the average of the coins."""

        equity = verdict.combine({name: self.equity(name) for name in shares}, shares)
        return equity, self.daily(equity), self.average


def run(part: str, half: int, halves: int) -> None:
    """The teams first, which decide, then the comparison books, for information only."""

    committed()
    if part == "catchup":
        read(HOME / "final.json")
    books = {"short": controls()["short"]} | entered() | controls()
    period = Period(part)
    for name in list(books)[half::halves]:
        period.run(name, books[name])
        print(part, name, "done", flush=True)


def visible_daily(team: str) -> pd.Series:
    """The entered book's returns on the teams' futures years."""

    days = design.interval(design.load()["calendar"]["futures"])
    result = read(HOME / "entries" / team / "result.json")
    return pd.Series(
        result["markets"]["futures"]["daily"], pd.date_range(*days, freq="D", inclusive="left")
    )


def final_book(results: dict[str, dict], daily: dict[str, pd.Series]) -> dict:
    """The final book and its volatility on the teams' futures years (V71 law P1 shape)."""

    volatility = {team: verdict.visible_volatility(series) for team, series in daily.items()}
    chosen = verdict.final_book(results, volatility)
    shares = chosen["shares"][design.load()["final_book"]["weight_sets"][0]]
    found = {"shares": shares, "members": chosen["members"], "results": results,
             "volatility": None}
    if shares:
        equity = verdict.combine({t: (1 + daily[t]).cumprod() for t in shares}, shares)
        returns = equity / equity.shift(fill_value=1.0) - 1
        found["volatility"] = verdict.visible_volatility(returns)
    return found


def choose() -> None:
    path = HOME / "final.json"
    if path.exists():
        raise SystemExit("the final book is already fixed")
    committed()
    holdout = Period("holdout")
    short = holdout.joins("short")["unique"]
    results = {team: holdout.joins(team, short) for team in entered()}
    found = final_book(results, {team: visible_daily(team) for team in results})
    atomic_json(path, found | {"always_short": short})
    print(f"Final book: {found['shares'] or 'empty'}. Commit {path}.")


def luck(periods: list[Period], teams: list[str]) -> float:
    """The t-value that 95% of tournaments stay below if none of these books has skill."""

    plain, own = [], []
    for name in teams:
        daily = [period.daily(period.equity(name)) for period in periods]
        plain.append(pd.concat(daily))
        own.append(pd.concat(verdict.beyond_market(d, p.average) for d, p in zip(daily, periods)))
    return verdict.line_of_luck(
        np.column_stack(plain),
        np.column_stack(own),
        len(periods[0].average),
        **design.load()["luck"],
    )


def decide() -> None:
    committed()
    path, final = HOME / "proof.json", read(HOME / "final.json")
    if path.exists():
        raise SystemExit("the verdict is already written")
    if not final["shares"]:
        found = {"verdict": "failed", "failed": ["no book passed the holdout"]}
    else:
        periods = [Period(part) for part in ("holdout", "catchup")]
        found = verdict.proof(
            *(period.combined(final["shares"]) for period in periods),
            volatility=final["volatility"],
            luck=luck(periods, list(entered())),
        )
    atomic_json(path, found)
    print(json.dumps(found, indent=1))


def table() -> None:
    fixed, final = read(HOME / "entries.json")["books"], read(HOME / "final.json")
    periods = {part: Period(part) for part in ("holdout", "catchup") if (OUT / part).exists()}
    names = list(fixed) + list(field.REFERENCES) + RANDOM
    rows = {
        part: {n: period.joins(n) for n in names if (period.out / f"{n}.json").exists()}
        for part, period in periods.items()
    }
    blank = {"sharpe": np.nan, "unique": np.nan}
    print("| Book | Idea | Visible score | Holdout | Holdout, market removed | Share | Why not |")
    print("|---|---|---|---|---|---|---|")
    for name, r in sorted(final["results"].items(), key=lambda item: -item[1]["unique"]):
        score = read(HOME / "entries" / name / "result.json")["score"]
        share = f"{final['shares'][name]:.0%}" if name in final["shares"] else ""
        print(
            f"| {name} | {fixed[name]['idea']['title']} | {score:+.2f} | {r['sharpe']:+.2f} | "
            f"{r['unique']:+.2f} | {share} | {', '.join(r['failed'])} |"
        )
    print("\n| Book | Holdout | Market removed | Catchup | Market removed | Catchup return |")
    print("|---|---|---|---|---|---|")
    for name in names[: -len(RANDOM)]:
        both = [rows.get(part, {}).get(name, blank) for part in ("holdout", "catchup")]
        done = name in rows.get("catchup", {})
        total = periods["catchup"].equity(name).iloc[-1] - 1 if done else np.nan
        cells = [f"{r[key]:+.2f}" for r in both for key in ("sharpe", "unique")]
        print(f"| {name} | {' | '.join(cells)} | {total:+.1%} |")
    for part, found in rows.items():
        chance = [found[name] for name in RANDOM if name in found]
        good = sum(r["joins"] for r in chance)
        print(f"\nRandom books that pass the rules in the {part}: {good} of {len(chance)}")


if __name__ == "__main__":
    if sys.argv[1] == "run":
        run(sys.argv[2], *(map(int, sys.argv[3:5]) if len(sys.argv) > 3 else (0, 1)))
    else:
        {"enter": enter, "choose": choose, "verdict": decide, "table": table}[sys.argv[1]]()
