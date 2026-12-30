"""V68 paper desk: the PROVEN combined book continued on observed data.

Roberto promoted the combined book to paper trading on 2026-12-30, after the sealed
verdict (state/top40v68/verdict.json: members, shares, t=2.20 vs luck 2.09). The desk
is five frozen member books run at their verdict shares, each in its own account,
marked against newly appended bars past the seam.

Paper authority permits NO real orders and NO live capital. The seam is frozen at the
catchup end (2026-12-29T00:00Z); appends beyond it are forward evidence only, never
retroactive. Every cycle re-proves parity: the replay of the frozen book must reproduce
the sealed catchup equity hour-for-hour up to the seam, or the cycle is refused and
forward numbers are withheld. Historical (sealed) and forward (paper) evidence stay
separate in every artefact this writes.

    python tools/v68_paper.py prepare
    python tools/v68_paper.py cycle [--proxy http://127.0.0.1:8000]
    python tools/v68_paper.py status

Design lineage: tools/paper_v63.py's laws (frozen source bytes, seam parity or refuse,
paper authority), expressed on V68's own exam/verdict machinery so the desk is the same
code path that rendered the verdict.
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
from crypto_trade.tournament.v68 import design, exam  # noqa: E402

PAPER = ROOT / "state" / "top40v68" / "paper"
SEALED = ROOT / "state" / "top40v68" / "sealed"
FIELD = ROOT / "state" / "top40v68" / "field"
VERDICT = ROOT / "state" / "top40v68" / "verdict.json"
KIT = ROOT / "tournament" / "top40-v68" / "kit"
SCHEMA = "top40-v68-paper-v1"


def sha(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def final_book(team: str) -> tuple[Path, dict, int]:
    """The exact book the verdict sealed: resolved by tools/v68_verdict.py's own rules."""

    if str(ROOT / "tools") not in sys.path:
        sys.path.insert(0, str(ROOT / "tools"))
    from v68_verdict import entered  # the single authority on which book entered the seal

    number, book, configuration = entered()[team]
    return book, configuration, number


def freeze_past_lifecycle(generation: Path, record: dict) -> Path:
    """Past-frozen law for the lifecycle table: terminations the sealed parent did not
    carry, with ``last_real_bar`` before the seam, are retroactive reinterpretations of
    history the verdict already rendered - they are dropped. Rows the parent carried, and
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
        # the copy inherits the sealed directory's read-only mode; as owner we lift it on
        # OUR OWN desk copy (blocks stay hardlinked; nothing is rewritten in place)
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
    verdict = json.loads(VERDICT.read_text())
    seam = pd.Timestamp(design.load()["calendar"]["catchup"]["end"])
    parents = sorted(pd.read_parquet(
        repo.generations_root() / design.store_id("futures") / "terminations.parquet"
    )["symbol"])
    desks = {}
    for team, share in verdict["shares"].items():
        source, configuration, number = final_book(team)
        anchor = pd.read_parquet(SEALED / "catchup" / f"{team}.parquet")["equity"]
        folder = PAPER / "desks" / team
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "book").mkdir(exist_ok=True)
        (folder / "book" / "strategy.py").write_bytes(source.read_bytes())
        (folder / "configuration.json").write_text(json.dumps(configuration, indent=1))
        anchor.to_frame("equity").to_parquet(folder / "anchor.parquet")
        desks[team] = {
            "share": share,
            "round": number,
            "source_sha": sha(folder / "book" / "strategy.py"),
            "book_sha": sha(source),
            "seam": str(seam),
        }
        assert sha(folder / "book" / "strategy.py") == sha(source)
    record = {
        "schema": SCHEMA,
        "authority": "Roberto, 2026-12-30: promote the V68 combined book to paper",
        "verdict_sha": sha(VERDICT),
        "design_sha": sha(ROOT / "tournament" / "top40-v68" / "design.json"),
        "seam": str(seam),
        "parent_terminations": parents,
        "scale_note": "members run as the teams sized them; the book earns through "
        "the verdict's frozen shares. No real orders.",
        "desks": desks,
    }
    if (PAPER / "desk.json").exists():  # prepare is idempotent: keep the live forward pointer
        before = json.loads((PAPER / "desk.json").read_text())
        for key in ("generation", "forward_since"):
            if key in before:
                record[key] = before[key]
    (PAPER / "desk.json").write_text(json.dumps(record, indent=1) + "\n")
    print(f"prepared {len(desks)} member desks under {PAPER}; seam {seam}")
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
    end = pd.Timestamp.now(tz="UTC").ceil("8h") + pd.Timedelta(hours=8)
    command = [
        sys.executable,
        str(ROOT / "tools" / "extend_generation.py"),
        "--generation",
        str(generation),
        "--in-place",
        "--out-root",
        str(store_root),
        "--proxy",
        proxy,
        "--end",
        end.isoformat(),
        "--admit-symbols",
        "4",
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
    settings["calendar"]["catchup"] = {
        "start": settings["calendar"]["catchup"]["start"],
        "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    curves, refused = {}, []
    for team, desk in record["desks"].items():
        folder = PAPER / "desks" / team
        if sha(folder / "book" / "strategy.py") != desk["source_sha"]:
            refused.append(f"{team}: frozen source moved")
            continue
        result = exam.replay(
            folder / "book" / "strategy.py", KIT, json.loads((folder / "configuration.json").read_text()),
            market, settings, "catchup",
        )
        equity, anchor = result["equity"], pd.read_parquet(folder / "anchor.parquet")["equity"]
        common = equity.index.intersection(anchor.index)
        common = common[common <= seam]
        drift = float((equity.loc[common] - anchor.loc[common]).abs().max())
        if not common.size or drift > 1e-9:
            refused.append(f"{team}: seam parity broken (drift {drift:.2e})")
            continue
        curves[team] = equity
    combined = None
    forward = {}
    if not refused and curves:
        combined = None
        for team, equity in curves.items():
            leg = record["desks"][team]["share"] * equity
            combined = leg if combined is None else combined + leg
        tail = combined[combined.index > seam]
        base = float(combined[combined.index <= seam].iloc[-1])
        path = tail / base
        daily = path / path.shift(fill_value=1.0) - 1.0
        daily = daily.groupby(daily.index.tz_convert("UTC").date).apply(lambda s: (1 + s).prod() - 1)
        forward = {
            "days_past_seam": int(len(path)),
            "forward_return": float(path.iloc[-1] - 1) if len(path) else 0.0,
            "forward_max_drawdown": float((1 - path / path.cummax()).max()) if len(path) else 0.0,
            "forward_daily": {str(k): round(float(v), 5) for k, v in daily.items()},
        }
    entry = {
        "schema": SCHEMA, "at": stamp, "generation": store_dir.name, "seam": str(seam),
        "complete": bool(curves) and len(curves) == len(record["desks"]),
        "members": {
            team: {
                "share": record["desks"][team]["share"],
                "seam_equity": float(equity[equity.index <= seam].iloc[-1]),
                "final_equity": float(equity.iloc[-1]),
                "forward_return": float(
                    equity.iloc[-1] / equity[equity.index <= seam].iloc[-1] - 1
                ),
                "forward_days": int((equity.index[-1] - seam).days),
            }
            for team, equity in curves.items()
        },
        "evidence_class": "paper" if forward else "refused",
        "refused": refused, "forward": forward,
        "authority": "no real orders, no live capital",
    }
    PAPER.mkdir(parents=True, exist_ok=True)
    with (PAPER / "cycles.jsonl").open("a") as handle:
        handle.write(json.dumps(entry) + "\n")
    for team, equity in curves.items():
        equity.to_frame("equity").to_parquet(PAPER / f"equity-{team}.parquet")
    if combined is not None:
        at_seam = float(combined[combined.index <= seam].iloc[-1])
        (combined / at_seam).to_frame("equity").to_parquet(PAPER / "equity-combined.parquet")
    print(json.dumps(entry, indent=1))
    return 0 if forward else 1


def status(args) -> int:
    line = (PAPER / "cycles.jsonl").read_text().splitlines()[-1]
    print(line)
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
