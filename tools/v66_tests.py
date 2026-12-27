"""V66's two hidden tests: the coins choose the final book, the era tests it once.

    uv run python tools/v66_tests.py enter                 # after the field; then commit
    taskset -c 19 uv run python tools/v66_tests.py coins   # writes final.json; then commit
    taskset -c 19 uv run python tools/v66_tests.py era     # writes proof.json
    uv run python tools/v66_tests.py table

``coins`` and ``era`` refuse to start while anything is uncommitted, and resume if interrupted.
Verdicts are written before the comparison books run, which are for information only.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd
import run_v66_field as field
import v65_controls

from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v65.exam import basket_returns
from crypto_trade.tournament.v66 import design, exam, verdict

HOME = design.HOME
OUT = field.STATE / "tests"
CONTROLS = {name: c for name, c in v65_controls.CONTROLS.items() if name != "cash"}
V65 = "v65-final"
ERA = ("era_top", "era_next")


def read(path: Path):
    return json.loads(path.read_text())


def enter(home: Path = HOME) -> None:
    """Copy each team's chosen book into the repository. This fixes what the tests will run."""

    path = home / "entries.json"
    if path.exists():
        raise SystemExit("the books are already fixed")
    rounds, books = design.load()["field"]["rounds"], {}
    for team in field.TEAMS:
        folder = field.STATE / "field" / team
        results = {n: folder / f"r{n}/result.json" for n in range(1, rounds + 1)}
        if missing := [n for n, result in results.items() if not result.exists()]:
            raise SystemExit(f"{team} has not finished rounds {missing}")
        valid = {n: read(result)["valid"] for n, result in results.items()}
        choice = folder / f"r{rounds}/final.json"
        try:
            chosen = read(choice) if choice.exists() else None
        except ValueError:
            chosen = None
        number = field.final_round(valid, chosen)
        if number is None:
            continue
        source = folder / f"r{number}/book/strategy.py"
        (home / "entries" / team).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, home / "entries" / team / "strategy.py")
        books[team] = {
            "round": number,
            "chosen_by_team": isinstance(chosen, dict) and chosen.get("round") == number,
            "strategy_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "configuration": read(folder / f"r{number}/configuration.json"),
        }
    atomic_json(path, {"kit": field.kit_hash(), "books": books})
    print(f"{len(books)} books fixed. Commit {home} before the tests.")


def entered(home: Path = HOME) -> dict[str, tuple]:
    """``{team: (strategy, kit, configuration)}``, exactly as fixed after the field."""

    fixed, found = read(home / "entries.json"), {}
    if fixed["kit"] != field.kit_hash():
        raise SystemExit("the kit changed after the books were fixed")
    for team, entry in fixed["books"].items():
        source = home / "entries" / team / "strategy.py"
        if hashlib.sha256(source.read_bytes()).hexdigest() != entry["strategy_sha256"]:
            raise SystemExit(f"{team}'s book changed after it was fixed")
        found[team] = (source, field.KIT, entry["configuration"])
    return found


def controls() -> dict[str, tuple]:
    kit = exam.V65_HOME / "kit"
    return {name: (field.CONTROLS, kit, c) for name, c in CONTROLS.items()}


def committed() -> None:
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--", "tournament/top40-v66", "tools", "src"],
        capture_output=True, text=True, check=True, cwd=design.ROOT,
    ).stdout  # fmt: skip
    if changed:
        raise SystemExit(f"commit first, so that nothing can change after a look:\n{changed}")
    if changed := design.changed_since_freeze():
        raise SystemExit(f"changed after the rules were frozen: {changed}")


class Tests:
    def __init__(self, out: Path = OUT, value: dict | None = None, ids: dict | None = None):
        self.out, self.design = out, value or design.load()
        ids = ids or read(HOME / "data.json")
        self.markets = {part: exam.store(ids[part]) for part in ("hidden", *ERA)}

    def period(self, part: str) -> dict:
        return self.design["calendar"][exam.PERIOD[part]]

    def run(self, part: str, name: str, book: tuple | None = None) -> pd.Series:
        """Hourly equity of a book in one part, replayed once and kept. No book: V65's final one."""

        path = self.out / part / f"{name}.json"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            market = self.markets[part]
            if name == V65:
                equity, errors = exam.v65_final_book(market, self.design, part)
                found = {"errors": errors}
            else:
                result = exam.replay(*book, market, self.design, part)
                equity = result["equity"]
                found = {key: result[key] for key in ("errors", "safety", "report")}
            equity.rename("equity").to_frame().to_parquet(path.with_suffix(".parquet"))
            atomic_json(path, found)
            print(part, name, "done", flush=True)
        return pd.read_parquet(path.with_suffix(".parquet"))["equity"]

    def join(self, name: str, book: tuple) -> dict:
        """The hidden coins' judgement of one book."""

        common = exam.common(self.run("hidden", V65), self.markets["hidden"], self.period("hidden"))
        daily = exam.daily(self.run("hidden", name, book), self.period("hidden"))
        safety = read(self.out / "hidden" / f"{name}.json")["safety"]
        return verdict.joins(daily, common, safety)

    def in_era(self, books: dict[str, tuple | None], shares: dict[str, float]) -> pd.Series:
        """Hourly equity of a team of books, half of the money on each group of coins."""

        parts = [
            verdict.combine({name: self.run(part, name, books[name]) for name in shares}, shares)
            for part in ERA
        ]
        return sum(parts) / len(parts)

    def prove(self, books: dict, shares: dict[str, float], volatility: float | None) -> dict:
        """The era's verdict. A comparison book without ``volatility`` is scaled by its own."""

        equity, period = self.in_era(books, shares), self.period("era_top")
        if volatility is None:
            volatility = verdict.visible_volatility(exam.daily(equity, period))
        basket = basket_returns(self.markets["era_top"], period)
        return verdict.proof(equity, basket, volatility=volatility)


def visible_daily(team: str) -> pd.Series:
    number = read(HOME / "entries.json")["books"][team]["round"]
    start, end = design.interval(design.load()["calendar"]["visible"])
    days = pd.date_range(start, end, freq="D", inclusive="left")
    return pd.Series(read(field.STATE / f"field/{team}/r{number}/result.json")["daily"], days)


def choose(results: dict[str, dict], daily: dict[str, pd.Series]) -> dict:
    """The final book and its volatility on the visible years."""

    volatility = {team: verdict.visible_volatility(series) for team, series in daily.items()}
    shares = verdict.final_book(results, volatility)
    found = {"shares": shares, "results": results, "volatility": None}
    if shares:
        equity = verdict.combine({t: (1 + daily[t]).cumprod() for t in shares}, shares)
        returns = equity / equity.shift(fill_value=1.0) - 1
        found["volatility"] = verdict.visible_volatility(returns)
    return found


def coins() -> None:
    path = HOME / "final.json"
    tests, books = Tests(), entered()
    if not path.exists():
        committed()
        results = {team: tests.join(team, book) for team, book in books.items()}
        atomic_json(path, choose(results, {team: visible_daily(team) for team in books}))
        print(f"Final book {read(path)['shares'] or 'empty'}. Commit {path}.", flush=True)
    for name, book in controls().items():
        atomic_json(OUT / f"hidden-{name}.json", tests.join(name, book))


def era() -> None:
    path, final = HOME / "proof.json", read(HOME / "final.json")
    tests, books = Tests(), entered()
    if not path.exists() and final["shares"]:
        committed()
        atomic_json(path, tests.prove(books, final["shares"], final["volatility"]))
        print("The verdict is written:", read(path)["verdict"], flush=True)
    for name, book in ({V65: None} | controls() | books).items():
        atomic_json(OUT / f"era-{name}.json", tests.prove({name: book}, {name: 1.0}, None))


def table() -> None:
    final = read(HOME / "final.json")
    print(
        "| Team | Idea | Sharpe | Unique | Joins | Share | Why not |\n|---|---|---|---|---|---|---|"
    )
    for team, r in sorted(final["results"].items(), key=lambda item: -item[1]["unique"]):
        share = f"{final['shares'][team]:.0%}" if r["joins"] else ""
        print(
            f"| {team} | {field.IDEA[team]} | {r['sharpe']:+.2f} | {r['unique']:+.2f} | "
            f"{'yes' if r['joins'] else 'no'} | {share} | {', '.join(r['failed'])} |"
        )
    joined = [read(p)["joins"] for p in OUT.glob("hidden-random-*.json")]
    print(f"\nRandom books that would join: {sum(joined)} of {len(joined)}")
    rows = {p.stem.removeprefix("era-"): read(p) for p in OUT.glob("era-*.json")}
    if (HOME / "proof.json").exists():
        rows["**final book**"] = read(HOME / "proof.json")
    print("\n| Hidden era | Sharpe | Return | Verdict | Not met |\n|---|---|---|---|---|")
    for name, r in sorted(rows.items(), key=lambda item: -item[1]["sharpe"]):
        if not name.startswith("random"):
            missing = ", ".join(r["failed"])
            print(
                f"| {name} | {r['sharpe']:+.2f} | {r['total']:+.1%} | {r['verdict']} | {missing} |"
            )
    chance = pd.Series([r["verdict"] for name, r in rows.items() if name.startswith("random")])
    print("\nRandom books in the hidden era:", chance.value_counts().to_dict())


if __name__ == "__main__":
    {"enter": enter, "coins": coins, "era": era, "table": table}[sys.argv[1]]()
