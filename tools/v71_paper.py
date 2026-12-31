"""V71 paper desk: Roberto's owner-pick of team-12 on observed data.

Promotion basis (recorded verbatim in desk.json): the V71 verdict was NOT PROVEN -
the combined book's every weight set was positive but its t (1.40-1.42) sat below
the line of luck (1.91). On 2026-12-31 Roberto directed promoting TEAM-12 ALONE:
the edition's only book positive in all five visible eras, on both seals, and on
every weighting (organizer_discretion_non_qualifying). Its forward tape is an
independent paper test; it never counts as ladder/verdict evidence, and the seals
stay spent.

Paper authority permits NO real orders and NO live capital. The seam is frozen at
the visible end (design calendar futures end, 2026-12-28T00:00Z); appends beyond it
are forward evidence only, never retroactive. Every cycle re-proves parity two ways:
the replay of the frozen r3 book over the extended desk store must reproduce the
graded anchor equity hour-for-hour up to the seam (drift <= 1e-9), and its era-
minimum score must equal the field's result.json score - or the cycle is refused and
forward numbers are withheld. Historical (sealed/visible) and forward (paper)
evidence stay separate in every artefact this writes.

    python tools/v71_paper.py prepare
    python tools/v71_paper.py cycle [--proxy http://127.0.0.1:8000] [--reuse-store]
    python tools/v71_paper.py status

Design lineage: tools/v68_paper.py's laws (frozen source bytes, seam parity or
refuse, past-frozen lifecycle, desk-scoped store), expressed on V71's own
exam/verdict machinery so the desk is the same code path that graded the rounds.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from crypto_trade.tournament.v9 import data_repository as repo  # noqa: E402
from crypto_trade.tournament.v9.store import CausalStore  # noqa: E402
from crypto_trade.tournament.v71 import design, exam, verdict  # noqa: E402

PAPER = ROOT / "state" / "top40v71" / "paper"
FIELD = ROOT / "state" / "top40v71" / "field"
VERDICT = ROOT / "state" / "top40v71" / "verdict.json"
KIT = ROOT / "tournament" / "top40-v71" / "kit"
TEAM = "team-12"  # the single promoted book, at full share
SCHEMA = "top40-v71-paper-v1"
PROMOTION_BASIS = (
    "organizer_discretion_non_qualifying: Roberto 2026-12-31 promoted team-12 alone to paper "
    "after the V71 verdict came back NOT PROVEN (all weight sets positive, t 1.41 < luck 1.91). "
    "Forward paper is an independent test of a pre-registered expectation, never ladder evidence."
)


def sha(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def final_book(team: str) -> tuple[Path, dict, int]:
    """The exact book the verdict sealed: resolved by tools/v71_verdict.py's own rules."""

    if str(ROOT / "tools") not in sys.path:
        sys.path.insert(0, str(ROOT / "tools"))
    from v71_verdict import entered  # the single authority on which book entered the seal

    number, book, configuration = entered()[team]
    return book, configuration, number


def score_of(equity: pd.Series, average: pd.Series, settings: dict) -> tuple[float, dict]:
    """The official visible score (era minimum) of an equity curve, on the graded window."""

    period = dict(settings["calendar"]["futures"])
    daily = exam.daily(equity[equity.index <= pd.Timestamp(period["end"])], period)
    era = verdict.by_era(daily, average.reindex(daily.index), design.ERAS)
    return min(era.values()), era


def freeze_past_lifecycle(generation: Path, record: dict) -> Path:
    """Past-frozen law for the lifecycle table: terminations the sealed parent did not
    carry, with ``last_real_bar`` before the seam, are retroactive reinterpretations of
    history the field already graded - they are dropped. Rows the parent carried, and
    genuine forward terminations (last_real_bar >= seam), stay.

    The extend tool seals its generation files read-only (that seal is deliberate and
    defeats in-place edits), so the freeze is a hardlinked sibling copy: only
    terminations.parquet is rewritten (never through a shared inode), the manifest
    re-canonicalised, and the copy carries its own new store id as its directory name -
    the store law that made the id the sha256 of the manifest bytes."""

    from crypto_trade.tournament.v9.store import canonical_json

    table = pd.read_parquet(generation / "terminations.parquet")
    parent = table[table["symbol"].isin(record["parent_terminations"])]
    forward = table[pd.to_datetime(table["last_real_bar"], utc=True)
                    >= pd.Timestamp(record["seam"])]
    forward = forward[~forward["symbol"].isin(parent["symbol"])]
    kept = pd.concat([parent, forward], ignore_index=True)
    dropped = len(table) - len(kept)
    if not dropped:
        return generation
    candidate = generation.parent / (generation.name + ".frozen-past")

    def _writable(folder: Path) -> None:
        for item in [folder, *folder.rglob("*")]:
            if item.is_dir():
                item.chmod(0o755)

    for folder in (candidate,) + tuple(
        p for p in generation.parent.iterdir() if p.name.endswith(".frozen-past") and p != candidate
    ):
        if folder.exists():
            _writable(folder)
            shutil.rmtree(folder)
    old = record.get("frozen_generation")  # the previous cycle's id-named copy: superseded now
    if old:
        prior = generation.parent / old
        if prior.exists() and prior != generation:
            _writable(prior)
            shutil.rmtree(prior)
    shutil.copytree(generation, candidate, copy_function=os.link)
    _writable(candidate)
    terminations = candidate / "terminations.parquet"
    terminations.unlink()  # never write through a shared inode
    kept.to_parquet(terminations, index=False)
    manifest_path = candidate / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    raw = terminations.read_bytes()
    entry = manifest["files"]["terminations.parquet"]
    entry["bytes"] = len(raw)
    if "sha256" in entry:
        entry["sha256"] = hashlib.sha256(raw).hexdigest()
    manifest_path.unlink()
    body = canonical_json(manifest)
    manifest_path.write_bytes(body)
    final = candidate.parent / hashlib.sha256(body).hexdigest()
    shutil.move(str(candidate), str(final))
    print(f"  dropped {dropped} retroactive terminations (last_real_bar before the seam); "
          f"frozen-past store {final.name[:16]}...")
    return final


def prepare(args) -> int:
    seam = pd.Timestamp(design.load()["calendar"]["futures"]["end"])
    parents = sorted(pd.read_parquet(
        repo.generations_root() / design.store_id("futures") / "terminations.parquet"
    )["symbol"])
    graded = json.loads((FIELD / TEAM / "r3" / "result.json").read_text())
    source, configuration, number = final_book(TEAM)
    folder = PAPER / "desks" / TEAM
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "book").mkdir(exist_ok=True)
    (folder / "book" / "strategy.py").write_bytes(source.read_bytes())
    (folder / "configuration.json").write_text(json.dumps(configuration, indent=1))
    assert sha(folder / "book" / "strategy.py") == sha(source)
    # the anchor: the graded replay's own store and window (the sealed futures generation,
    # with the exam's visible_history clamp that the field's mounts were also cut by)
    mount = exam.store("futures")
    settings = json.loads(json.dumps(design.load()))
    base = exam.replay(folder / "book" / "strategy.py", KIT, configuration, mount, settings, "futures")
    anchor = base["equity"]
    if anchor.name is None:
        anchor.index.name = "time"
    anchor.to_frame("equity").to_parquet(folder / "anchor.parquet")
    score, era = score_of(anchor, exam.average(mount, settings["calendar"]["futures"]), settings)
    if abs(score - graded["score"]) > 1e-6 or any(
        abs(era[k] - graded["by_era"][k]) > 1e-6 for k in era
    ):
        raise SystemExit(f"anchor replay disagrees with the graded r3: {score} vs {graded['score']}")
    record = {
        "schema": SCHEMA,
        "authority": "no real orders, no live capital",
        "promotion_basis": PROMOTION_BASIS,
        "verdict": "NOT PROVEN",
        "verdict_sha": sha(VERDICT),
        "design_sha": sha(ROOT / "tournament" / "top40-v71" / "design.json"),
        "seam": str(seam),
        "parent_terminations": parents,
        "scale_note": f"{TEAM} round {number} at share 1.0, sized as the team sized it",
        "graded_score": graded["score"], "graded_by_era": graded["by_era"],
        "anchor_note": "parity baseline: graded r3 replay on the field mount (hourly equity)",
        "desks": {TEAM: {"share": 1.0, "round": number,
                         "source_sha": sha(folder / "book" / "strategy.py"),
                         "book_sha": sha(source), "seam": str(seam)}},
    }
    if (PAPER / "desk.json").exists():  # prepare is idempotent: keep the live forward pointer
        before = json.loads((PAPER / "desk.json").read_text())
        for key in ("generation", "forward_since", "frozen_generation"):
            if key in before:
                record[key] = before[key]
    (PAPER / "desk.json").write_text(json.dumps(record, indent=1) + "\n")
    print(f"prepared {TEAM} (round {number}, share 1.0) under {PAPER}; seam {seam}; "
          f"anchor parity vs graded r3 exact")
    return 0


def extend(proxy: str, record: dict) -> Path:
    """Append the desk's own forward store past the seam, additively, one live copy.

    First cycle: the sealed futures generation enters as a hardlink copy under the paper root
    (blocks shared, files replaced never mutated, so the sealed parent stays byte-exact).
    Later cycles extend that copy in place: the superseded directory is removed only after the
    new one verifies. The shared generations root never receives paper writes."""

    store_root = PAPER / "store"
    store_root.mkdir(parents=True, exist_ok=True)
    if record.get("generation") and (store_root / record["generation"]).exists():
        generation = store_root / record["generation"]
    else:
        sealed = repo.generations_root() / design.store_id("futures")
        generation = store_root / sealed.name
        if not generation.exists():
            shutil.copytree(sealed, generation, copy_function=os.link)
    # the last CLOSED hour (a future end pre-allocated NaN hours the next run never refilled,
    # and freezing the bar seconds after it closes fails the finality probe for good)
    end = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=5)).floor("h")
    command = [
        sys.executable,
        str(ROOT / "tools" / "extend_generation.py"),
        "--generation", str(generation),
        "--in-place",
        "--out-root", str(store_root),
        "--proxy", proxy,
        "--end", end.isoformat(),
        "--admit-symbols", "4",
        "--frozen-past-weeks",
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        (PAPER / "extend-failure.log").write_text(result.stdout[-8000:] + "\n" + result.stderr[-4000:])
        raise SystemExit(f"append failed:\n{result.stdout[-1500:]}\n{result.stderr[-1500:]}")
    for line in result.stdout.splitlines():
        if line.startswith("extended generation "):
            return store_root / line.split()[-1]
    raise SystemExit(f"append produced no generation identity:\n{result.stdout[-1500:]}")


def cycle(args) -> int:
    record = json.loads((PAPER / "desk.json").read_text())
    seam = pd.Timestamp(record["seam"])
    stamp = pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds")
    if args.reuse_store and record.get("generation") \
            and not (PAPER / "store" / record["generation"]).exists():
        record["generation"] = None  # stale pointer after an in-place supersede
    if args.reuse_store and record.get("generation"):
        generation = PAPER / "store" / record["generation"]
    else:
        generation = extend(args.proxy, record)
        record["generation"] = generation.name
        record["forward_since"] = record.get("forward_since", stamp)
        (PAPER / "desk.json").write_text(json.dumps(record, indent=1) + "\n")
    store_dir = freeze_past_lifecycle(generation, record)
    record["frozen_generation"] = store_dir.name
    (PAPER / "desk.json").write_text(json.dumps(record, indent=1) + "\n")
    market = CausalStore.open(store_dir, verify=False)
    settings = json.loads(json.dumps(design.load()))
    end = pd.Timestamp(market.end).tz_convert("UTC").normalize()
    settings["calendar"]["futures"] = {
        "start": settings["calendar"]["futures"]["start"],
        "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    desk = record["desks"][TEAM]
    folder = PAPER / "desks" / TEAM
    refused = []
    if sha(folder / "book" / "strategy.py") != desk["source_sha"]:
        refused.append(f"{TEAM}: frozen source moved")
        equity = None
    else:
        result = exam.replay(
            folder / "book" / "strategy.py", KIT,
            json.loads((folder / "configuration.json").read_text()),
            market, settings, "futures",
        )
        equity = result["equity"]
        anchor = pd.read_parquet(folder / "anchor.parquet")["equity"]
        common = equity.index.intersection(anchor.index)
        common = common[common <= seam]
        drift = float((equity.loc[common] - anchor.loc[common]).abs().max())
        if not common.size or drift > 1e-9:
            refused.append(f"{TEAM}: seam parity broken (drift {drift:.2e})")
            equity = None
        else:
            score, _ = score_of(equity, exam.average(market, settings["calendar"]["futures"]), settings)
            if abs(score - record["graded_score"]) > 1e-6:
                refused.append(f"{TEAM}: score drifted {score} vs {record['graded_score']}")
                equity = None
    forward = {}
    if equity is not None:
        past = equity[equity.index <= seam]
        path = equity[equity.index > seam] / float(past.iloc[-1])
        daily = path / path.shift(fill_value=1.0) - 1.0
        daily = daily.groupby(daily.index.tz_convert("UTC").date).apply(lambda s: (1 + s).prod() - 1)
        forward = {
            "days_past_seam": int((equity.index[-1] - seam).days),
            "forward_return": float(path.iloc[-1] - 1) if len(path) else 0.0,
            "forward_max_drawdown": float((1 - path / path.cummax()).max()) if len(path) else 0.0,
            "forward_daily": {str(k): round(float(v), 5) for k, v in daily.items()},
        }
    entry = {
        "schema": SCHEMA, "at": stamp, "generation": store_dir.name, "seam": str(seam),
        "complete": equity is not None,
        "members": {} if equity is None else {TEAM: {
            "share": desk["share"],
            "seam_equity": float(equity[equity.index <= seam].iloc[-1]),
            "final_equity": float(equity.iloc[-1]),
            "forward_return": float(equity.iloc[-1] / equity[equity.index <= seam].iloc[-1] - 1),
            "forward_days": int((equity.index[-1] - seam).days),
        }},
        "evidence_class": "paper_owner_pick_non_qualifying" if forward else "refused",
        "refused": refused, "forward": forward,
        "promotion_basis": record["promotion_basis"],
        "authority": "no real orders, no live capital",
    }
    with (PAPER / "cycles.jsonl").open("a") as handle:
        handle.write(json.dumps(entry) + "\n")
    if equity is not None:
        at_seam = float(equity[equity.index <= seam].iloc[-1])
        (equity / at_seam).to_frame("equity").to_parquet(PAPER / f"equity-{TEAM}.parquet")
    print(json.dumps(entry, indent=1))
    return 0 if forward else 1


def status(args) -> int:
    print((PAPER / "cycles.jsonl").read_text().splitlines()[-1])
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").set_defaults(function=prepare)
    runner = commands.add_parser("cycle")
    runner.add_argument("--proxy", default="http://127.0.0.1:8000")
    runner.add_argument("--reuse-store", action="store_true",
                        help="extend is already current (fresh crash-recovery); replay without refetching")
    runner.set_defaults(function=cycle)
    commands.add_parser("status").set_defaults(function=status)
    args = parser.parse_args()
    return args.function(args)


if __name__ == "__main__":
    sys.exit(main())
