#!/usr/bin/env python3
"""Edition design lint — namespace-agnostic (stdlib only, reads design.json).

Roberto law (2026-12-28), encoded as machine errors:
  L1  evidence_class 'forward' may not carry a promotion ladder;
  L2  every ladder window must EXIST: holdout (and any sealed replay catchup) inside
      data.coverage — a gate on bars nobody has yet is not renderable inside the clock;
  L3  holdout >= 104 weeks (2-year sealed window);
  L4  training/visible wall <= holdout start - maturity_gap_days (teams blind by
      construction), and holdout end + maturity_gap_days <= catchup start — in V67 law
      the catchup is a SEALED HISTORICAL replay window (Jul..Dec 2026), part of the
      verdict, not a live paper desk;
  L5  the sealed block must end where the tape ends: coverage.end - max(holdout.end,
      catchup.end) beyond the disclosed margin is an undeclared burned tail (error
      unless disclosed via data.prior_exposure).

Exit code 0 = design may run a real tournament; 1 = law violations; 2 = unreadable.

Usage: python3 tools/simple/lint_edition_design.py <design.json>
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone

HOLDOUT_MIN_WEEKS = 104          # Roberto 2026-12-28: 2-year sealed holdout inside existing data
CATCHUP_MIN_WEEKS = 24           # 6-month catchup is HISTORICAL too (Jul..Dec, inside the tape)


def _ts(value: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError(f"timestamp must be explicit UTC: {value!r}")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _period(node: dict, label: str, errors: list[str]) -> tuple[datetime, datetime] | None:
    try:
        start, end = _ts(node["start"]), _ts(node["end"])
    except (KeyError, ValueError) as exc:
        errors.append(f"L0 {label}: unreadable period ({exc})")
        return None
    if end <= start:
        errors.append(f"L0 {label}: end must be after start")
        return None
    return start, end


def lint(design: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    notes: list[str] = []
    calendar = design.get("calendar") or {}
    data = design.get("data") or {}
    coverage = _period(data.get("coverage", {}), "data.coverage", errors)

    evidence = data.get("evidence_class")
    training = _period(calendar.get("training") or calendar.get("development") or {}, "training", errors)
    holdout = _period(calendar.get("holdout", {}), "holdout", errors)
    catchup = _period(calendar.get("catchup", {}), "catchup", errors) if "catchup" in calendar else None
    gap_days = calendar.get("maturity_gap_days")
    if not isinstance(gap_days, int) or gap_days < 0:
        gap_days = 0

    # L1 — forward-class ladders are rejected tournament law (V64's fatal geometry).
    if evidence == "forward":
        errors.append(
            "L1 evidence_class='forward': promotion gates on calendar-future bars are rejected "
            "(Roberto 2026-12-28); the edition can never render its verdict inside its clock"
        )

    # L2 — every ladder window must exist in the declared coverage. The post-verdict paper
    # catchup is promotion, not a qualification gate: it may be future ONLY when explicitly
    # declared class="paper" (or "diagnostic"); a silent replay-window catchup must exist.
    if coverage is not None:
        cov_lo, cov_hi = coverage
        catchup_is_paper = isinstance(calendar.get("catchup"), dict) and calendar["catchup"].get(
            "class") in ("paper", "diagnostic")
        for label, win in (("holdout", holdout), ("catchup", catchup)):
            if win is None or (label == "catchup" and catchup_is_paper):
                continue
            lo, hi = win
            if lo < cov_lo or hi > cov_hi:
                errors.append(
                    f"L2 {label} {lo.date()}..{hi.date()} is outside data.coverage "
                    f"{cov_lo.date()}..{cov_hi.date()}: a gate on bars that do not exist is "
                    "not a tournament gate (catchup is a sealed HISTORICAL window; a live "
                    "paper desk is not a gate — declare class='paper' if so intended)"
                )

    # L3 — the sealed holdout is a 2-year window.
    if holdout is not None:
        lo, hi = holdout
        weeks = (hi - lo).days / 7
        if weeks < HOLDOUT_MIN_WEEKS - 1:
            errors.append(
                f"L3 holdout is {weeks:.0f} weeks; the sealed generalization window must be "
                f">= {HOLDOUT_MIN_WEEKS} weeks (2 years)"
            )
        else:
            notes.append(f"holdout: {weeks:.0f} weeks sealed")
        # L4 — teams blind by construction; and catchup keeps its maturity gap after the holdout
        # (V67 law: the catchup is a sealed HISTORICAL replay window, not a calendar wait).
        if training is not None:
            t_end = training[1]
            if t_end > lo - timedelta(days=gap_days):
                errors.append(
                    f"L4 training wall {t_end.date()} is not >= {gap_days}d before holdout start "
                    f"{lo.date()}: teams would see sealed bars"
                )
        if catchup is not None:
            if catchup[0] < hi + timedelta(days=gap_days):
                errors.append(
                    f"L4 catchup start {catchup[0].date()} is not >= {gap_days}d after holdout end "
                    f"{hi.date()}: sealed phases must keep their maturity gaps"
                )
        # L5 — burned tail after the SEALED BLOCK (holdout + catchup).
        sealed_hi = max(hi, catchup[1]) if catchup is not None else hi
        if coverage is not None:
            slack = (coverage[1] - sealed_hi).days
            if slack > gap_days:
                disclosed = any(
                    _ts(e["period"]["start"]) < coverage[1] and _ts(e["period"]["end"]) >= sealed_hi
                    for e in data.get("prior_exposure", [])
                    if isinstance(e, dict) and "period" in e
                )
                msg = (
                    f"L5 data.coverage extends {slack}d past the sealed block end "
                    f"({coverage[1].date()} > {sealed_hi.date()})"
                )
                (notes if disclosed else errors).append(
                    msg + (" (disclosed via prior_exposure)" if disclosed else "; undeclared burned tail — disclose or retract")
                )

    if catchup is not None and evidence != "forward":
        weeks = (catchup[1] - catchup[0]).days / 7
        if weeks < CATCHUP_MIN_WEEKS - 1:
            errors.append(
                f"catchup is {weeks:.0f} weeks; catchup law is >= {CATCHUP_MIN_WEEKS} weeks (6 months)"
            )
        else:
            notes.append(f"catchup: {weeks:.0f} weeks")
    return errors, notes


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    try:
        design = json.loads(open(argv[1]).read())
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read {argv[1]}: {exc}")
        return 2
    errors, notes = lint(design)
    edition = design.get("edition", argv[1])
    for note in notes:
        print(f"note  [{edition}] {note}")
    for err in errors:
        print(f"ERROR [{edition}] {err}")
    print(
        f"{'FAIL' if errors else 'PASS'}: {len(errors)} law violation(s) in {edition}"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
