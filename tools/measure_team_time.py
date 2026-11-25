"""Split a round clock into research and validation, exactly.

The codex rollout records every tool call with a timestamp. A long command returns
"Process running with session ID N" and is then polled with ``write_stdin`` until it exits. The
command's span is therefore the first output that names its session to the last one, and the
polls must not overwrite which command opened the session.

    research   = thinking + reading docs/files + writing strategy and screening code
    validation = running numeric code: the team's own backtests, `t14 simulate`, `t14 evaluate`
"""

import glob
import json
import sys
from datetime import datetime


def stamp(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def classify(command):
    if "t14 evaluate" in command:
        return "host_evaluate"
    if "t14 simulate" in command:
        return "host_simulate"
    python = "python3" in command or "python " in command
    numeric = any(w in command for w in ("t14data", "backtest", "screen", "np.", "numpy", "pandas", "panel"))
    if python and numeric:
        return "local_validation"
    if any(w in command for w in ("cat >", "apply_patch", "sed -i", "tee ")):
        return "research_write"
    return "research_io"


def measure(stage):
    files = sorted(glob.glob(stage + "/home/.codex/sessions/**/*.jsonl", recursive=True))
    calls, sessions, opened, last_seen, polls = {}, {}, {}, {}, {}
    spans, times = [], []
    token = "Process running with session ID "

    for path in files:
        for line in open(path):
            try:
                event = json.loads(line)
            except Exception:
                continue
            when = event.get("timestamp")
            payload = event.get("payload") or {}
            if not when:
                continue
            times.append(stamp(when))
            kind = payload.get("type")
            if kind == "function_call" and payload.get("name") == "exec_command":
                try:
                    command = json.loads(payload.get("arguments") or "{}").get("cmd", "")
                except Exception:
                    command = ""
                calls[payload.get("call_id")] = (when, command)
            elif kind == "function_call" and payload.get("name") == "write_stdin":
                try:
                    polls[payload.get("call_id")] = str(
                        json.loads(payload.get("arguments") or "{}").get("session_id")
                    )
                except Exception:
                    pass
            elif kind == "function_call_output":
                out = str(payload.get("output") or "")
                cid = payload.get("call_id")
                if token in out:
                    number = out.split(token, 1)[1].split()[0].strip(".")
                    last_seen[number] = stamp(when)
                    if number not in opened and cid in calls:
                        opened[number] = calls[cid]
                        sessions[number] = calls[cid]
                elif "Process exited with code" in out:
                    number = polls.get(cid)
                    if number in sessions or number in opened:
                        began, command = sessions.pop(number, opened[number])
                        spans.append((stamp(when) - stamp(began), command))
                        last_seen.pop(number, None)
                    elif cid in calls:
                        began, command = calls[cid]
                        spans.append((stamp(when) - stamp(began), command))
                elif cid in calls:
                    began, command = calls[cid]
                    spans.append((stamp(when) - stamp(began), command))

    # a session still running when the round ended is charged up to its last observed poll
    for number, (began, command) in sessions.items():
        end = last_seen.get(number, max(times))
        spans.append((end - stamp(began), command))

    if not times:
        return None
    wall = max(times) - min(times)
    buckets, counts = {}, {}
    for seconds, command in spans:
        if seconds < 0 or seconds > 5400:
            continue
        kind = classify(command or "")
        buckets[kind] = buckets.get(kind, 0.0) + seconds
        counts[kind] = counts.get(kind, 0) + 1
    executed = sum(buckets.values())
    return dict(stage=stage.rstrip("/").split("/")[-1][:8], wall=wall, executed=executed,
                thinking=max(wall - executed, 0.0), buckets=buckets, counts=counts)


for stage in sys.argv[1:]:
    r = measure(stage.rstrip("/"))
    if not r:
        print(stage, "no rollout")
        continue
    b, c = r["buckets"], r["counts"]
    local = b.get("local_validation", 0.0)
    sim = b.get("host_simulate", 0.0)
    ev = b.get("host_evaluate", 0.0)
    io = b.get("research_io", 0.0)
    write = b.get("research_write", 0.0)
    validation = local + sim + ev
    research = r["thinking"] + io + write
    print(f"\n== {r['stage']}")
    print(f"   wall clock        {r['wall']/60:7.1f} min")
    print(f"   RESEARCH          {research/60:7.1f} min ({100*research/r['wall']:4.1f}%)"
          f"   thinking {r['thinking']/60:.1f} + reading {io/60:.1f} + writing {write/60:.1f}")
    print(f"   VALIDATION        {validation/60:7.1f} min ({100*validation/r['wall']:4.1f}%)"
          f"   local {local/60:.1f} ({c.get('local_validation',0)} runs), "
          f"simulate {sim/60:.1f} ({c.get('host_simulate',0)}), "
          f"evaluate {ev/60:.1f} ({c.get('host_evaluate',0)})")