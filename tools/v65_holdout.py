"""Open V65's holdout once: every team's book, the six references and the 40 random books.

    uv run python tools/v65_holdout.py freeze               # after the field; then commit
    taskset -c 19 uv run python tools/v65_holdout.py open   # once; resumes if interrupted
    uv run python tools/v65_holdout.py table

``freeze`` fixes what will be graded before any sealed price is read. ``open`` refuses to start
until that is committed. All books go through the same code as the practice holdout.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd
import run_v65_field as field
import v65_controls as controls

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.snapshot import freeze_forward
from crypto_trade.tournament.v65 import design, verdict
from crypto_trade.tournament.v65.exam_b import exam_b_generation

HOME = design.ROOT / "tournament/top40-v65"
OUT = design.ROOT / "state/top40v65/holdout"
# The live store V65's visible snapshot was frozen from. It holds every coin since 2020.
LIVE = design.ROOT.parent / (
    "quant-portfolio-blind-top40-v18/state/top40v18/releases/"
    "65660a243bcff2a81fc5906d5a47d42eb0bc652ad4f9b6bd6ee265b337d9e76e/paper/team-06/market/forward"
)


def entries(home: Path = HOME) -> dict:
    """Copy each team's chosen book into the repository and describe it. No book: ``None``."""

    rounds, found = design.load()["field"]["rounds"], {}
    for team in field.TEAMS:
        folder = field.STATE / "field" / team
        results = {n: folder / f"r{n}/result.json" for n in range(1, rounds + 1)}
        if missing := [n for n, path in results.items() if not path.exists()]:
            raise SystemExit(f"{team} has not finished rounds {missing}")
        valid = {n: json.loads(path.read_text())["valid"] for n, path in results.items()}
        choice = folder / f"r{rounds}/final.json"
        try:
            chosen = json.loads(choice.read_text()) if choice.exists() else None
        except ValueError:
            chosen = None
        number = field.final_round(valid, chosen)
        found[team] = None
        if number is not None:
            book = home / "entries" / team
            book.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(folder / f"r{number}/book/strategy.py", book / "strategy.py")
            source = (book / "strategy.py").read_bytes()
            found[team] = {
                "round": number,
                "chosen_by_team": bool(chosen) and chosen.get("round") == number,
                "strategy_sha256": hashlib.sha256(source).hexdigest(),
                "configuration": json.loads((folder / f"r{number}/configuration.json").read_text()),
            }
    return found


def freeze() -> None:
    path = HOME / "holdout.json"
    end = pd.Timestamp(design.load()["calendar"]["holdout"]["end"])
    if pd.Timestamp.now(tz="UTC") < end + pd.Timedelta(hours=2):
        raise SystemExit(f"the holdout is not over yet: it ends {end}")
    if path.exists():
        raise SystemExit("already frozen: a holdout is fixed once")
    books = entries()
    exam_a = freeze_forward(LIVE, repo.generations_root(), end=end)
    exam_b = exam_b_generation(repo.generations_root() / exam_a, repo.generations_root())
    fixed = {"data": {"exam_a": exam_a, "exam_b": exam_b}, "kit": field.kit_hash(), "books": books}
    path.write_text(json.dumps(fixed, indent=1) + "\n")
    print(
        f"{sum(b is not None for b in books.values())} books fixed. Commit {HOME} before opening."
    )


def books(fixed: dict, home: Path = HOME) -> dict:
    found = {}
    for team, entry in fixed["books"].items():
        if entry is None:
            continue
        source = home / "entries" / team / "strategy.py"
        if hashlib.sha256(source.read_bytes()).hexdigest() != entry["strategy_sha256"]:
            raise SystemExit(f"{team}'s book changed after it was fixed")
        found[team] = (source, field.KIT, entry["configuration"])
    for name, configuration in controls.CONTROLS.items():
        found[name] = (controls.STRATEGY, field.KIT, configuration)
    return found


def open_holdout() -> None:
    fixed = json.loads((HOME / "holdout.json").read_text())
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--", HOME, design.ROOT / "tools", design.ROOT / "src"],
        capture_output=True, text=True, check=True, cwd=design.ROOT,
    ).stdout  # fmt: skip
    if changed:
        raise SystemExit(f"commit first, so that nothing can change after a look:\n{changed}")
    if fixed["kit"] != field.kit_hash():
        raise SystemExit("the kit changed after the books were fixed")
    controls.run(books(fixed), OUT, value=design.load(), data=fixed["data"])
    table()


def final_weights() -> dict[str, float]:
    paths = {name: OUT / f"{name}.json" for name in field.TEAMS}
    teams = {name: json.loads(p.read_text()) for name, p in paths.items() if p.exists()}
    return verdict.final_book(teams, {n: r["visible_volatility"] for n, r in teams.items()})


def table() -> None:
    """Every book, passed or not, best score first; then the final book."""

    results = {path.stem: json.loads(path.read_text()) for path in OUT.glob("*.json")}
    teams = {name: r for name, r in results.items() if name in field.TEAMS}
    shown = teams | {name: results[name] for name in controls.REFERENCES if name in results}
    print(
        "| Book | Score | Top 40 | Next 40 | Crash | Rally | Flat | Advances | Why not "
        "| Stopped early |"
    )
    print("|---|---|---|---|---|---|---|---|---|---|")
    for name, r in sorted(shown.items(), key=lambda item: -(item[1]["score"] or 0)):
        if r["score"] is None:
            print(f"| {name} | - | - | - | - | - | - | no | {', '.join(r['failed'])} | |")
            continue
        kinds = " | ".join(f"{r['conditions'].get(k, 0):+.1%}" for k in ("crash", "rally", "flat"))
        early = ", ".join(f"{x}: {why}" for x, why in zip(("top", "next"), r["stopped"]) if why)
        print(
            f"| {name} | {r['score']:+.2f} | {r['exam_a']:+.2f} | {r['exam_b']:+.2f} | {kinds} | "
            f"{'yes' if r['advances'] else 'no'} | {', '.join(r['failed'])} | {early} |"
        )
    random = [r for name, r in results.items() if name.startswith("random")]
    print(f"\nRandom books that advance: {sum(r['advances'] for r in random)} of {len(random)}")
    weights = {name: round(w, 3) for name, w in final_weights().items()}
    print("Final book:", weights or "none advanced")


if __name__ == "__main__":
    {"freeze": freeze, "open": open_holdout, "table": table}[sys.argv[1]]()
