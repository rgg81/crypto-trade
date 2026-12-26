#!/usr/bin/env python
"""V64 organizer disk hygiene: prune data/top40v64/stress-cache.

The stress cache is pure derived content: entries are keyed by
(base-shape, transformation) digests and are rebuilt on demand by any replay that
needs them. NO release, certificate or sealed verdict binds cache bytes — only
report identities. Entries currently OPEN by any process (via /proc/<pid>/fd) are
never touched; the newest --keep-newest entries are protected; everything older is
evicted (LRU). Default is DRY RUN; pass --apply to delete.

Usage:  python tools/prune_v64_stress_cache.py [--apply] [--keep-newest 8]
"""
from __future__ import annotations

import argparse
import os
import shutil
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data/top40v64/stress-cache"
SUFFIXES = ("", ".json", ".lock", ".started.json")


def force_remove(path: Path) -> None:
    """Sealed cache trees are dr-xr-xr-x inside; restore write bits top-down, then delete."""
    for dp, dirs, _files in os.walk(str(path)):
        os.chmod(dp, 0o700)
        for dn in dirs:
            os.chmod(os.path.join(dp, dn), 0o700)
    shutil.rmtree(path)


def referenced_names() -> set[str]:
    """Cache keys with an FD currently open by ANY process."""
    refs: set[str] = set()
    marker = "top40v64/stress-cache/"
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        fd_dir = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    link = os.readlink(f"{fd_dir}/{fd}")
                except OSError:
                    continue
                if marker in link:
                    part = link.split(marker, 1)[1].split("/")[0]
                    for suf in (".started.json", ".lock", ".json"):
                        if part.endswith(suf):
                            part = part[: -len(suf)]
                            break
                    refs.add(part)
        except OSError:
            continue
    return refs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    ap.add_argument("--keep-newest", type=int, default=8,
                    help="protect this many most-recent entries regardless of age")
    ap.add_argument("--older-than-hours", type=float, default=3.0,
                    help="only evict entries untouched for this long (live-run race guard)")
    args = ap.parse_args()

    if not CACHE.exists():
        print("no cache dir")
        return 0
    live = referenced_names()
    entries: list[tuple[float, int, str]] = []
    seen: set[str] = set()
    for path in CACHE.iterdir():
        name = path.name
        for suf in (".started.json", ".lock", ".json"):
            if name.endswith(suf):
                name = name[: -len(suf)]
                break
        if name in seen or not (CACHE / name).is_dir():
            continue
        seen.add(name)
        size = 0
        for dp, _dn, fns in os.walk(CACHE / name):
            for fn in fns:
                try:
                    size += (Path(dp) / fn).stat().st_size
                except OSError:
                    pass
        mtime = max((CACHE / (name + suf)).stat().st_mtime
                    for suf in SUFFIXES if (CACHE / (name + suf)).exists())
        entries.append((mtime, size, name))
    entries.sort(reverse=True)  # newest first

    keep, evict = [], []
    now = time.time()
    for i, (mtime, size, name) in enumerate(entries):
        young = now - mtime < args.older_than_hours * 3600
        if name in live or i < args.keep_newest or young:
            keep.append((name, size, "live" if name in live else ("recent" if i < args.keep_newest else "young")))
        else:
            evict.append((mtime, name, size))
    freed = sum(s for _, _, s in evict)
    print(f"cache: {len(entries)} entries, {sum(e[1] for e in entries)/2**30:.1f} GiB "
          f"(shared blocks — du-visible is lower) total; live-referenced: {len(live)}")
    for _mtime, name, size in evict:
        print(f"  EVICT {name[:16]}… {size/2**30:.2f} GiB")
    for name, size, why in keep:
        print(f"  keep  {name[:16]}… {size/2**30:.2f} GiB  ({why})")
    print(f"{'APPLYING' if args.apply else 'DRY RUN'}: would free up to {freed/2**30:.1f} GiB")
    if args.apply:
        for _mtime, name, _size in evict:
            if name in referenced_names():   # rescan: a live worker grabbed it since planning
                print(f"  SKIP {name[:16]}… became live")
                continue
            try:
                for suf in SUFFIXES:
                    p = CACHE / (name + suf)
                    if p.is_dir():
                        force_remove(p)
                    elif p.exists():
                        p.chmod(0o600)
                        p.unlink()
            except OSError as exc:
                print(f"  FAIL {name[:16]}… {exc}")
        print("prune pass complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
