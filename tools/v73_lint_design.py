#!/usr/bin/env python3
"""V73 calendar law tripwire — run BEFORE freezing any edition design.

Forked from the V64-line lint. Both geometries are recognised and the same blindness laws are
enforced, mirrored where needed; V73 itself is FORWARD: the field designs on 2021-2024 and the
two sealed periods (2.5 years) lie LATER, inside the same tape.

Laws (V73):
  V1  holdout >= 104 weeks (2 years, sealed, inside the tape);
  V2  catchup >= 24 weeks (six months, sealed and historical);
  V3  the graded wall and the seals never share a weekly return:
        forward: graded.end + gap <= holdout.start
        inverted: catchup.end + gap <= visible_history <= graded.start
  V4  holdout.end + gap <= catchup.start (a free week between the seals, V68 law);
  V5  both sealed windows lie fully inside the tape [--tape-start --tape-end];
  V6  no forward-class ladder (V64's death rule);
  V7  inverted geometry must carry calendar.visible_history (the teams' history floor).

Usage:
  python3 tools/v73_lint_design.py <design.json> [--tape-start 2017-08-17] [--tape-end 2026-12-28]
  python3 tools/v73_lint_design.py --selftest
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


def lint(design: dict, tape_start: date, tape_end: date, gap_days: int) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    notes: list[str] = []
    cal = design.get("calendar") or {}
    try:
        graded = max(_d(cal[p]["end"]) for p in ("spot", "futures") if p in cal)
        graded_start = min(_d(cal[p]["start"]) for p in ("spot", "futures") if p in cal)
        hold = (_d(cal["holdout"]["start"]), _d(cal["holdout"]["end"]))
        catch = (_d(cal["catchup"]["start"]), _d(cal["catchup"]["end"]))
    except (KeyError, ValueError, TypeError) as exc:
        return [f"V0 unreadable calendar: {exc}"], notes

    if design.get("data", {}).get("evidence_class") == "forward":
        errors.append("V6 forward-class ladder: gates on bars that do not exist are not law (V64 F1)")

    w_hold = (hold[1] - hold[0]).days / 7
    w_catch = (catch[1] - catch[0]).days / 7
    if w_hold < V1_HOLDOUT_MIN_WEEKS:
        errors.append(f"V1 holdout {w_hold:.0f}w < {V1_HOLDOUT_MIN_WEEKS}w (2 years)")
    else:
        notes.append(f"holdout {hold[0]}..{hold[1]} = {w_hold:.0f}w sealed")
    if w_catch < V2_CATCHUP_MIN_WEEKS:
        errors.append(f"V2 catchup {w_catch:.0f}w < {V2_CATCHUP_MIN_WEEKS}w")
    else:
        notes.append(f"catchup {catch[0]}..{catch[1]} = {w_catch:.0f}w sealed")

    inverted = hold[1] <= _d(cal["futures"]["start"])
    if inverted:
        notes.append("geometry: INVERTED (the seals are older than the graded years)")
        floor = cal.get("visible_history")
        if floor is None:
            errors.append("V7 inverted calendars must state calendar.visible_history")
        else:
            floor = _d(floor)
            if catch[1] + timedelta(days=gap_days) > floor:
                errors.append(
                    f"V3i catchup end {catch[1]} + {gap_days}d gap runs into the history floor {floor}"
                )
            if floor > _d(cal["futures"]["start"]):
                errors.append(f"V3i history floor {floor} starts after the graded futures years")
    else:
        notes.append("geometry: forward (the seals are later than the graded years)")
        if graded + timedelta(days=gap_days) > hold[0]:
            errors.append(
                f"V3f graded wall {graded} + {gap_days}d gap overlaps holdout start {hold[0]}"
            )
    if hold[1] + timedelta(days=gap_days) > catch[0]:
        errors.append(
            f"V4 holdout end {hold[1]} + {gap_days}d gap overlaps catchup start {catch[0]}"
        )
    for label, (lo, hi) in (("holdout", hold), ("catchup", catch)):
        if hi > tape_end or lo < tape_start:
            errors.append(f"V5 {label} {lo}..{hi} outside the tape {tape_start}..{tape_end}")
        if lo >= hi:
            errors.append(f"V0 {label}: end must be after start")
    if graded_start < tape_start:
        errors.append(f"V5 graded start {graded_start} before tape start {tape_start}")
    if not errors:
        last = max(catch[1], hold[1])
        notes.append(f"verdict renderable from existing data by {last}; ladder IS -> "
                     "holdout -> catchup -> paper")
    return errors, notes


def _fixture_v73() -> dict:
    return {"edition": "v73", "calendar": {
        "spot": {"start": "2018-04-16", "end": "2020-06-29"},
        "visible_history": "2023-07-24",
        "futures": {"start": "2024-07-01", "end": "2026-12-28"},
        "holdout": {"start": "2021-01-18", "end": "2023-01-16"},
        "catchup": {"start": "2023-01-23", "end": "2023-07-17"}}}


def _fixture_v68() -> dict:  # the forward geometry still passes
    return {"edition": "v68", "calendar": {
        "spot": {"start": "2018-04-16", "end": "2020-06-29"},
        "futures": {"start": "2021-01-18", "end": "2024-06-24"},
        "holdout": {"start": "2024-07-01", "end": "2026-06-29"},
        "catchup": {"start": "2026-07-06", "end": "2026-12-28"}}}


def _fixture_v64() -> dict:
    # V64's real death geometry (abridged from tournament/top40-v64/design.json)
    return {"edition": "v64-frozen", "data": {"evidence_class": "forward"}, "calendar": {
        "futures": {"start": "2021-10-04", "end": "2026-12-21"},
        "holdout": {"start": "2027-01-18", "end": "2029-01-15"},
        "catchup": {"start": "2029-01-22", "end": "2029-05-14"}}}


def selftest() -> int:
    tape, start, gap = date(2026, 12, 28), date(2017, 8, 17), 7
    cases = [("V73 inverted geometry", _fixture_v73(), True),
             ("V68 forward geometry", _fixture_v68(), True),
             ("V64 frozen design (future seals)", _fixture_v64(), False)]
    leaked = _fixture_v73()
    leaked["calendar"]["visible_history"] = "2022-01-03"
    cases.append(("history floor inside the sealed era", leaked, False))
    nofloor = _fixture_v73()
    del nofloor["calendar"]["visible_history"]
    cases.append(("inverted without visible_history", nofloor, False))
    tight = _fixture_v73()
    tight["calendar"]["catchup"] = {"start": "2023-01-09", "end": "2023-07-03"}
    cases.append(("no free week between the seals", tight, False))
    short = _fixture_v73()
    short["calendar"]["holdout"] = {"start": "2022-01-17", "end": "2023-01-16"}
    cases.append(("52-week holdout", short, False))
    ok = True
    for label, design, want in cases:
        errors, _ = lint(design, start, tape, gap)
        got = not errors
        ok = ok and got == want
        print(f"{'OK ' if got == want else 'BAD'} {label}: "
              f"{'pass' if got else errors[0].split(':')[0]} (want {'pass' if want else 'reject'})")
    print("SELFTEST", "GREEN" if ok else "RED")
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    tape_end, tape_start, gap = date(2026, 12, 28), date(2017, 8, 17), 7
    pos = [a for a in argv[1:] if not a.startswith("--")]
    if "--tape-end" in argv:
        tape_end = _d(argv[argv.index("--tape-end") + 1])
    if "--tape-start" in argv:
        tape_start = _d(argv[argv.index("--tape-start") + 1])
    if "--gap-days" in argv:
        gap = int(argv[argv.index("--gap-days") + 1])
    if "--selftest" in argv:
        return selftest()
    if len(pos) != 1:
        print(__doc__)
        return 2
    try:
        design = json.load(open(pos[0]))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read {pos[0]}: {exc}")
        return 2
    errors, notes = lint(design, tape_start, tape_end, gap)
    for n in notes:
        print(f"note  [{design.get('edition', pos[0])}] {n}")
    for e in errors:
        print(f"ERROR [{design.get('edition', pos[0])}] {e}")
    print(f"{'FAIL' if errors else 'PASS'}: {len(errors)} law violation(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
