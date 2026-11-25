#!/usr/bin/env python3
"""Organizer-only live monitor for a V14 research round.

Reads the release ledger, the stage clock and the participant's own inference log
and prints what the team is actually doing right now: clock, spend, latest
commands, files touched, evaluation attempts and host refusals.

    python3 tools/watch_v14.py                 # one report
    python3 tools/watch_v14.py --follow        # report, then stream new activity
    python3 tools/watch_v14.py --team team-01 --round 1 --tail 8

This never writes to a lane, ledger or clock. It is read-only diagnostics.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STAGE = Path.home() / ".top40v14-stage"
STATE = ROOT / "state/top40v14"


def _utc(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%H:%M:%S")


def _age(stamp: float) -> str:
    delta = max(0.0, time.time() - stamp)
    return f"{delta:6.0f}s ago"


def latest_release() -> Path:
    releases = sorted(
        (path for path in STATE.glob("*/*") if (path / "release.json").is_file()),
        key=lambda path: (path / "release.json").stat().st_mtime,
    )
    if not releases:
        raise SystemExit("no V14 release found under state/top40v14")
    return releases[-1]


def latest_stage() -> Path | None:
    stages = [path for path in STAGE.iterdir() if path.is_dir() and (path / "cfg").is_dir()]
    if not stages:
        return None
    return max(stages, key=lambda path: (path / "clock").stat().st_mtime)


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def clock_report(stage: Path | None) -> dict:
    if stage is None:
        return {}
    budget = read_json(stage / "clock/budget.json") or {}
    return dict(
        stage=stage.name[:10],
        remaining=budget.get("remaining_seconds"),
        round=budget.get("round"),
        written=budget.get("written_utc"),
    )


def session_report(release: Path, team: str, number: int) -> dict:
    sessions = release / "native-rounds" / str(number) / "sessions" / f"{team}.json"
    return read_json(sessions) or {}


def tickets(release: Path, team: str) -> dict:
    path = release / "ledger/research.sqlite"
    if not path.is_file():
        return {}
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        out = {}
        rounds = [dict(row) for row in db.execute("select * from rounds")]
        out["rounds"] = rounds
        try:
            rows = db.execute(
                "select status, count(*) from requests group by status"
            ).fetchall()
            out["requests"] = {row[0]: row[1] for row in rows}
        except sqlite3.Error:
            pass
        db.close()
        return out
    except sqlite3.Error:
        return {}


def inference_summary(release: Path, number: int, team: str, tail: int) -> dict:
    """The participant's own provider log: what it asked for and what it ran."""
    directory = release / "native-rounds" / str(number) / "session-logs"
    logs = sorted(directory.glob("*.inference.jsonl"), key=lambda p: p.stat().st_mtime)
    if not logs:
        return {"logs": 0, "requests": 0, "commands": [], "tools": {}, "errors": []}
    requests = 0
    tokens_in = 0
    tokens_out = 0
    reasoning = 0
    last_at = None
    commands: list[tuple[float | None, str]] = []
    tools: dict[str, int] = {}
    errors: list[str] = []
    for path in logs:
        try:
            handle = path.open()
        except OSError:
            continue
        with handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get("event")
                if kind == "usage_observed":
                    usage = event.get("usage") or {}
                    tokens_in += usage.get("input_tokens") or 0
                    tokens_out += usage.get("output_tokens") or 0
                    details = usage.get("output_tokens_details") or {}
                    reasoning += details.get("reasoning_tokens") or 0
                elif kind == "completed":
                    requests += 1
                    last_at = event.get("at")
                    for call in event.get("executables") or []:
                        name = call.get("name") or "call"
                        tools[name] = tools.get(name, 0) + 1
                        arguments = call.get("arguments")
                        if isinstance(arguments, str):
                            try:
                                arguments = json.loads(arguments)
                            except ValueError:
                                pass
                        text = ""
                        if isinstance(arguments, dict):
                            text = arguments.get("cmd") or arguments.get("command") or ""
                            if not text:
                                text = json.dumps(arguments)[:200]
                        else:
                            text = str(arguments)[:200]
                        text = " ".join(str(text).split())
                        commands.append((event.get("at"), text[:220]))
                elif kind in ("error", "refused", "provider_error"):
                    errors.append(json.dumps(event)[:300])
    return {
        "logs": len(logs),
        "requests": requests,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "reasoning": reasoning,
        "last_at": last_at,
        "commands": commands[-tail:],
        "tools": tools,
        "errors": errors,
    }


def lane_report(stage: Path | None) -> list:
    if stage is None:
        return []
    lane = stage / "lane"
    if not lane.is_dir():
        return []
    rows = []
    for path in sorted(lane.rglob("*")):
        if not path.is_file() or ".t14-host" in path.parts:
            continue
        stat = path.stat()
        rows.append((stat.st_mtime, str(path.relative_to(lane)), stat.st_size))
    rows.sort(reverse=True)
    return rows[:10]


def host_activity(stage: Path | None, tail: int) -> dict:
    if stage is None:
        return {}
    outbox = stage / "feedback" / "public" / "outbox"
    out = dict(requests=0, refusals=[], latest=[])
    if not outbox.is_dir():
        out["requests"] = 0
        return out
    entries = sorted(outbox.glob("*.json"), key=lambda p: p.stat().st_mtime)
    out["requests"] = len(entries)
    for path in entries:
        payload = read_json(path) or {}
        response = payload.get("response") or {}
        stamp = path.stat().st_mtime
        if response.get("ok") is not True:
            out["refusals"].append((stamp, json.dumps(response)[:200]))
        out["latest"].append((stamp, json.dumps(response)[:120]))
    out["latest"] = out["latest"][-tail:]
    return out


def report(team: str, number: int, tail: int) -> dict:
    release = latest_release()
    stage = latest_stage()
    info = dict(
        release=release.name[:12],
        generated=_utc(time.time()),
        clock=clock_report(stage),
        session=session_report(release, team, number),
        ledger=tickets(release, team),
        inference=inference_summary(release, number, team, tail),
        lane=lane_report(stage),
        host=host_activity(stage, tail),
    )
    return info


def render(info: dict) -> str:
    lines = []
    clock = info["clock"]
    remaining = clock.get("remaining")
    lines.append(
        f"== {info['generated']}  release {info['release']}  stage {clock.get('stage','?')}"
    )
    if remaining is not None:
        used = 5400 - float(remaining)
        lines.append(
            f"   clock {float(remaining):7.1f}s left of 5400  ({used:6.1f}s used, "
            f"{100*used/5400:4.1f}%)"
        )
    session = info["session"]
    if session:
        lines.append(
            f"   status {session.get('status')}  role {session.get('role')}  "
            f"attempts {session.get('attempts')}"
        )
        if session.get("stopping_reason"):
            lines.append(f"   stopped: {session['stopping_reason'][:220]}")
    inf = info["inference"]
    if inf.get("requests"):
        lines.append(
            f"   provider: {inf['requests']} requests, "
            f"{inf['tokens_in']:,} in / {inf['tokens_out']:,} out "
            f"({inf['reasoning']:,} reasoning), "
            f"last {_age(inf['last_at']) if inf.get('last_at') else 'n/a'}"
        )
        if inf.get("tools"):
            top = sorted(inf["tools"].items(), key=lambda kv: -kv[1])[:4]
            lines.append("   tools: " + ", ".join(f"{k}×{v}" for k, v in top))
    host = info["host"]
    if host.get("requests") is not None:
        lines.append(
            f"   host operations: {host['requests']} responses, "
            f"{len(host.get('refusals') or [])} refusals"
        )
        for stamp, text in (host.get("refusals") or [])[-3:]:
            lines.append(f"     REFUSED {_utc(stamp)} {text}")
    lane = info["lane"]
    if lane:
        lines.append("   lane (newest first):")
        for stamp, name, size in lane[:6]:
            lines.append(f"     {_utc(stamp)} {_age(stamp)} {size:>8,}  {name}")
    if inf.get("commands"):
        lines.append("   latest participant commands:")
        for stamp, text in inf["commands"]:
            when = _utc(stamp) if stamp else "?"
            lines.append(f"     {when} {text}")
    if inf.get("errors"):
        lines.append("   inference errors:")
        for text in inf["errors"][-3:]:
            lines.append(f"     {text}")
    if info["ledger"].get("requests"):
        lines.append(f"   ledger requests: {info['ledger']['requests']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--team", default="team-01")
    parser.add_argument("--round", type=int, default=1)
    parser.add_argument("--tail", type=int, default=6)
    parser.add_argument("--follow", action="store_true", help="poll and print deltas")
    parser.add_argument("--interval", type=float, default=20.0)
    args = parser.parse_args(argv)

    print(render(report(args.team, args.round, args.tail)), flush=True)
    if not args.follow:
        return 0
    seen = 0
    try:
        while True:
            time.sleep(args.interval)
            info = report(args.team, args.round, args.tail)
            count = info["inference"].get("requests") or 0
            session = info["session"]
            if count != seen:
                new = info["inference"].get("commands") or []
                print(
                    f"\n-- {_utc(time.time())} +{count - seen} requests "
                    f"(total {count}) clock {info['clock'].get('remaining')}",
                    flush=True,
                )
                for stamp, text in new[-3:]:
                    print(f"   {_utc(stamp) if stamp else '?'} {text}", flush=True)
                seen = count
            if session.get("status") not in (None, "running"):
                print(render(info), flush=True)
                return 0
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
