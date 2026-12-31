"""V73 step 5b — the sealed verdict: holdout picks, catchup tests the one final book.

Every sealed replay runs ONCE. The result is cached under state/top40v73/sealed/ and appended to
SEALED.json (team, round, part, times, book and design hashes); re-running this tool reads the
cache and never replays a sealed part twice. Nothing here changes a decision rule. V73 reports
the A/B honestly: rho of the new fold score AND of V68's era-minimum shadow against the seal.

    taskset -c 17,18 OMP_NUM_THREADS=1 uv run python tools/v73_verdict.py
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v73 import design, exam, feedback, verdict

ROOT = design.ROOT
HOME = design.HOME
KIT = design.HOME / "kit"
FIELD = ROOT / "state/top40v73/field"
SEALED = ROOT / "state/top40v73/sealed"
LEDGER = ROOT / "state/top40v73/SEALED.json"
CONTROLS = HOME / "controls"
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


def lifecycle_epoch() -> dict:
    """Law P9: commit the lifecycle tables' identity at the seal. Bytes before, rows after."""

    out = {}
    for market in ("spot", "futures"):
        root = repo.generations_root() / design.store_id(market)
        path = root / "terminations.parquet"
        frame = pd.read_parquet(path)
        out[market] = {
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "rows": int(len(frame)),
        }
    return out


def preflight() -> None:
    """Law P8: run the whole decide-path once on VISIBLE dates before the seal is spent.

    Same functions, same files, same shapes — two adjacent windows taken from the graded years,
    with two real books and the controls. Catches plumbing crashes (a pandas version, a shape
    mismatch) without burning one sealed replay. These curves decide nothing and are never shown.
    """

    settings = design.load()
    store = exam.store("futures")
    late = pd.Timestamp(settings["calendar"]["futures"]["end"])
    windows = {
        "holdout": {"start": str(late - pd.Timedelta(weeks=52)), "end": str(late - pd.Timedelta(weeks=26))},
        "catchup": {"start": str(late - pd.Timedelta(weeks=25)), "end": str(late)},
    }
    settings = settings | {"calendar": settings["calendar"] | windows}
    averages = {p: exam.average(store, windows[p]) for p in PARTS}
    books = [("control-long", CONTROLS / "strategy.py", {"book": "long", "seed": 0}),
             ("control-random-1", CONTROLS / "strategy.py", {"book": "random", "seed": 1})]
    field = sorted(FIELD.glob("team-*/r3"))
    extra = []
    for record in field[:2]:
        extra.append((record.parent.name, record / "book/strategy.py",
                      json.loads((record / "configuration.json").read_text())))
    for team, path, config in books + extra:
        folder = ROOT / "state/top40v73/preflight"
        folder.mkdir(parents=True, exist_ok=True)
        for part in PARTS:
            result = exam.replay(path, KIT, config, store, settings, part)
            result["equity"].to_frame("equity").to_parquet(folder / f"{part}-{team}.parquet")
        print("replayed", team, flush=True)
    print("PREFLIGHT PLUMBING OK (no sealed part was opened)", flush=True)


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
        side = ROOT / "tournament/top40-v73/controls"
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

    rule = settings["final_book"]
    own = {
        t: verdict.beyond_market(dailies[t]["holdout"], averages["holdout"]) for t in books
    }
    chosen = verdict.final_book(
        results, volatility, own=own, cap=rule["member_correlation_cap"],
        weight_sets=rule["weight_sets"],
    )
    print("members:", chosen["members"], "dropped:", chosen["dropped"], flush=True)
    epoch = lifecycle_epoch()

    # the edition's own audit (law P3-V73): did the visible structure predict the seal?
    unique_seal = {t: verdict.unique(dailies[t]["holdout"], averages["holdout"]) for t in books}
    visible = {}
    for team, (number, _, _) in books.items():
        graded = json.loads((FIELD / team / f"r{number}/result.json").read_text())
        gates = graded.get("gates") or {}
        visible[team] = {
            "fold": graded["score"], "shadow_min": graded["shadow_score"],
            "worst_block": gates.get("worst_block"),
            "no_catastrophic_season": gates.get("no_catastrophic_season"),
            "stress_mean": gates.get("stress_mean"),
            "stress_floor_ok": gates.get("stress_floor_ok"),
        }
    rho_fold = verdict.spearman({t: visible[t]["fold"] for t in books}, unique_seal)
    rho_min = verdict.spearman({t: visible[t]["shadow_min"] for t in books}, unique_seal)
    print(f"rho (fold vs seal): {rho_fold:+.2f} | rho (era-min shadow vs seal): {rho_min:+.2f}",
          flush=True)

    def combined(part: str, shares: dict) -> pd.Series:
        return verdict.combine(
            {t: pd.read_parquet(SEALED / part / f"{t}.parquet")["equity"] for t in shares},
            shares,
        )

    plain = np.column_stack([dailies[t]["holdout"].to_numpy() for t in books])
    stacked = np.column_stack([own[t].to_numpy() for t in books])
    luck_block = settings["luck"]
    days = len(averages["holdout"])
    line = verdict.line_of_luck(plain[:days], stacked[:days], days, **luck_block)
    print(f"line of luck (t, {luck_block['tournaments']} tournaments): {line:+.2f}", flush=True)

    pooled = sum(chosen["shares"][rule["weight_sets"][0]][t] * pd.Series(
        json.loads((FIELD / t / f"r{books[t][0]}/result.json").read_text())
        ["markets"]["futures"]["daily"]) for t in chosen["members"])
    visible_vol = verdict.visible_volatility(pooled)

    proofs = {}
    for name, shares in chosen["shares"].items():
        if not shares:
            proofs[name] = {"verdict": "no members"}
            continue
        equity = {part: combined(part, shares) for part in PARTS}
        daily = {part: exam.daily(equity[part], settings["calendar"][part]) for part in PARTS}
        found = verdict.proof(
            (equity["holdout"], daily["holdout"], averages["holdout"]),
            (equity["catchup"], daily["catchup"], averages["catchup"]),
            volatility=visible_vol, luck=line,
        )
        found.pop("daily", None)
        proofs[name] = found
        print(name, found["verdict"], f"t {found['t_value']:+.2f}", flush=True)

    prequential = {}
    split = pd.Timestamp(rule["prequential_split"])
    for name in chosen["shares"]:
        if chosen["members"]:
            prequential[name] = verdict.prequential(
                {t: dailies[t]["holdout"] for t in chosen["members"]},
                averages["holdout"], chosen["members"], split=split, weight_set=name,
            )
            print("prequential", name, prequential[name]["sharpe"], flush=True)

    out = {"entered": {t: n for t, (n, _, _) in books.items()},
           "baseline_unique": baseline, "line_of_luck": line,
           "teams": {t: r | {"volatility": volatility[t]} for t, r in results.items()},
           "visible": visible, "rho_fold_vs_seal": rho_fold,
           "rho_shadow_vs_seal": rho_min,
           "members": chosen["members"], "dropped_by_cap": chosen["dropped"],
           "shares": chosen["shares"], "proofs": proofs, "prequential": prequential,
           "lifecycle_epoch": epoch, "visible_volatility": visible_vol,
           "rule": "PROVEN only if every weight set clears the line (V73 law P1)",
           "trials_note": settings["meta"]["program_trials"]}
    verdicts = [p.get("verdict") for p in proofs.values()]
    out["verdict"] = "proven" if verdicts and all(v == "proven" for v in verdicts) else (
        "positive, not proven" if any(v == "proven" for v in verdicts)
        else "failed" if all("failed" in str(v) or v is None for v in verdicts) else str(verdicts))
    print("VERDICT:", out["verdict"], flush=True)
    atomic = ROOT / "state/top40v73/verdict.json"
    atomic.write_text(json.dumps(out, indent=1, default=str) + "\n")
    print("written", atomic)


if __name__ == "__main__":
    if "--preflight" in sys.argv:
        preflight()
    else:
        main()
