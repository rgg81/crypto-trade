#!/usr/bin/env python3
"""V68 calendar law tripwire — run BEFORE freezing any edition design.

Forked from the V64-line lint (quant-portfolio-blind-top40-v64
tools/simple/lint_edition_design.py) and adapted to the V67-line design schema
(calendar parts: spot, futures = graded-visible; holdout, catchup = SEALED).

V68 law (Roberto 2026-12-28 + V64 post-mortem F1 + V67 §2):
  V1  holdout >= 104 weeks (2 years, sealed, inside the tape);
  V2  catchup >= 24 weeks (Jul..Dec — six months, SEALED AND HISTORICAL, not a paper wait);
  V3  graded wall (later of spot/futures end) + gap <= holdout.start (free week, V67 law);
  V4  holdout.end + gap <= catchup.start  (NEW in V68: V67 ran the seals back-to-back);
  V5  both sealed windows lie fully inside the tape (--tape-end, default 2026-12-28);
  V6  no forward-class ladder (V64's death rule: gates on bars that do not exist).

Usage:
  python3 tools/v68_lint_design.py <design.json> [--tape-end 2026-12-28] [--gap-days 7]
  python3 tools/v68_lint_design.py --selftest   # embedded fixtures + V67's own design
Exit: 0 PASS / 1 violations / 2 unreadable.
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone

V1_HOLDOUT_MIN_WEEKS = 104
V2_CATCHUP_MIN_WEEKS = 24


def _d(value) -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        v = value.strip()
        if len(v) == 10:
            return date.fromisoformat(v)
        return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc).date()
    raise ValueError(f"not a date: {value!r}")


def lint(design: dict, tape_end: date, gap_days: int) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    notes: list[str] = []
    cal = design.get("calendar") or {}
    try:
        graded = max(_d(cal[p]["end"]) for p in ("spot", "futures") if p in cal)
        hold = (_d(cal["holdout"]["start"]), _d(cal["holdout"]["end"]))
        catch = (_d(cal["catchup"]["start"]), _d(cal["catchup"]["end"]))
    except (KeyError, ValueError, TypeError) as exc:
        return [f"V0 unreadable calendar: {exc}"], notes

    if design.get("data", {}).get("evidence_class") == "forward":
        errors.append("V6 forward-class ladder: gates on bars that do not exist are not law (V64 F1)")

    w_hold = (hold[1] - hold[0]).days / 7
    w_catch = (catch[1] - catch[0]).days / 7
    # V1 / V2 — Roberto sizes
    if w_hold < V1_HOLDOUT_MIN_WEEKS:
        errors.append(f"V1 holdout {w_hold:.0f}w < {V1_HOLDOUT_MIN_WEEKS}w (2 years)")
    else:
        notes.append(f"holdout {hold[0]}..{hold[1]} = {w_hold:.0f}w sealed")
    if w_catch < V2_CATCHUP_MIN_WEEKS:
        errors.append(f"V2 catchup {w_catch:.0f}w < {V2_CATCHUP_MIN_WEEKS}w (Jul..Dec; historical, not a paper wait)")
    else:
        notes.append(f"catchup {catch[0]}..{catch[1]} = {w_catch:.0f}w sealed")
    # V3 / V4 — free weeks
    if graded + timedelta(days=gap_days) > hold[0]:
        errors.append(
            f"V3 graded wall {graded} + {gap_days}d gap overlaps holdout start {hold[0]}: "
            "a weekly return would touch both the visible and the sealed slice"
        )
    if hold[1] + timedelta(days=gap_days) > catch[0]:
        errors.append(
            f"V4 holdout end {hold[1]} + {gap_days}d gap overlaps catchup start {catch[0]}: "
            "the two sealed phases need a free week between them (V68 law; V67 ran them back-to-back)"
        )
    # V5 — seals inside the tape
    for label, (lo, hi) in (("holdout", hold), ("catchup", catch)):
        if hi > tape_end:
            errors.append(
                f"V5 {label} ends {hi}, past tape end {tape_end}: calendar-future gates are the V64 "
                "failure class — verdict must render from existing data"
            )
        if lo >= hi:
            errors.append(f"V0 {label}: end must be after start")
    if not errors:
        notes.append(f"verdict renderable from existing data by {max(catch[1], hold[1])}; ladder IS -> holdout -> catchup -> paper")
    return errors, notes


def _fixture_v68() -> dict:
    return {"edition": "v68-draft", "calendar": {
        "spot": {"start": "2018-05-07T00:00:00Z", "end": "2020-06-29T00:00:00Z"},
        "futures": {"start": "2021-01-18T00:00:00Z", "end": "2024-06-24T00:00:00Z"},
        "holdout": {"start": "2024-07-01T00:00:00Z", "end": "2026-06-29T00:00:00Z"},
        "catchup": {"start": "2026-07-06T00:00:00Z", "end": "2026-12-28T00:00:00Z"}}}


def _fixture_v64() -> dict:
    # V64's real death geometry (abridged from tournament/top40-v64/design.json)
    return {"edition": "v64-frozen", "data": {"evidence_class": "forward"}, "calendar": {
        "futures": {"start": "2021-10-04T00:00:00Z", "end": "2026-12-21T00:00:00Z"},
        "holdout": {"start": "2027-01-18T00:00:00Z", "end": "2029-01-15T00:00:00Z"},
        "catchup": {"start": "2029-01-22T00:00:00Z", "end": "2029-05-14T00:00:00Z"}}}


def selftest(path_v67: str) -> int:
    tape = date(2026, 12, 28)
    cases = []
    cases.append(("v68 draft geometry", _fixture_v68(), True))
    cases.append(("V64 frozen design (future seals)", _fixture_v64(), False))
    try:
        cases.append(("V67 design.json (back-to-back seals)", json.load(open(path_v67)), False))
    except OSError as exc:
        print(f"note: cannot read {path_v67}: {exc}")
    short_hold = _fixture_v68()
    short_hold["calendar"]["holdout"] = {"start": "2025-07-07T00:00:00Z", "end": "2026-06-29T00:00:00Z"}
    cases.append(("52-week holdout", short_hold, False))
    short_catch = _fixture_v68()
    short_catch["calendar"]["catchup"] = {"start": "2026-11-30T00:00:00Z", "end": "2026-12-28T00:00:00Z"}
    cases.append(("4-week catchup", short_catch, False))
    tight = _fixture_v68()
    tight["calendar"]["futures"]["end"] = "2024-06-30T00:00:00Z"
    cases.append(("wall without free week before holdout", tight, False))
    ok = True
    for label, design, want_pass in cases:
        errors, _notes = lint(design, tape, 7)
        got_pass = not errors
        tag = "OK " if got_pass == want_pass else "BAD"
        ok = ok and got_pass == want_pass
        first = errors[0] if errors else "PASS"
        print(f"{tag} {label}: {'pass' if got_pass else errors[0].split(':')[0]} (want {'pass' if want_pass else 'reject'}) — {first}")
    print("SELFTEST", "GREEN" if ok else "RED")
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    tape_end, gap = date(2026, 12, 28), 7
    skip_next = False
    pos = []
    for a in argv[1:]:
        if skip_next:
            skip_next = False
            continue
        if a in ("--tape-end", "--gap-days"):
            skip_next = True
            continue
        if not a.startswith("--"):
            pos.append(a)
    if "--tape-end" in argv:
        tape_end = _d(argv[argv.index("--tape-end") + 1])
    if "--gap-days" in argv:
        gap = int(argv[argv.index("--gap-days") + 1])
    if "--selftest" in argv:
        return selftest("tournament/top40-v67/design.json")
    if len(pos) != 1:
        print(__doc__)
        return 2
    try:
        design = json.load(open(pos[0]))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read {pos[0]}: {exc}")
        return 2
    errors, notes = lint(design, tape_end, gap)
    for n in notes:
        print(f"note  [{design.get('edition', pos[0])}] {n}")
    for e in errors:
        print(f"ERROR [{design.get('edition', pos[0])}] {e}")
    print(f"{'FAIL' if errors else 'PASS'}: {len(errors)} law violation(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
