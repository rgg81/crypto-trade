"""Audit a participant kit for organizer leakage before it is handed to a team.

`verify_kit` already proves the file set equals the reviewed manifest. This checks the other
direction: that the contents of those files carry nothing a blind participant must not see and
nothing that reveals the host's own tree.

Run it against any kit directory. Exit status is non-zero if anything is found.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Tokens that only exist on the organizer side. A participant kit is a standalone project:
# it must not name the host's package, state roots, teams, editions, or calibration runs.
FORBIDDEN = {
    "/home/": "an absolute organizer path",
    "crypto_trade": "the organizer package name",
    "crypto-trade-data": "the organizer market data directory",
    "state/top40v": "the organizer state root",
    "data/top40v": "the organizer market store",
    ".top40v64-stage": "the organizer stage root",
    "private/": "the organizer private tree",
    "team-0": "a team identity",
    "calibration-": "a calibration run name",
    "top40v51": "a prior edition",
    "top40-v52": "a prior edition",
    "top40v52": "a prior edition",
    "top40-v53": "a prior edition",
    "top40v53": "a prior edition",
    "top40-v54": "a prior edition",
    "top40v54": "a prior edition",
    "top40-v55": "a prior edition",
    "top40v55": "a prior edition",
    "top40-v56": "a prior edition",
    "top40v56": "a prior edition",
    "top40-v57": "a prior edition",
    "top40v57": "a prior edition",
    "top40-v58": "a prior edition",
    "top40v58": "a prior edition",
    "top40-v59": "a prior edition",
    "top40v59": "a prior edition",
    "top40-v60": "a prior edition",
    "top40v60": "a prior edition",
    "top40-v61": "a prior edition",
    "top40v61": "a prior edition",
    "top40-v51": "a prior edition",
    "top40v50": "a prior edition",
    "top40-v50": "a prior edition",
    "top40v49": "a prior edition",
    "top40-v49": "a prior edition",
    "top40v36": "a prior edition",
    "top40-v36": "a prior edition",
    "top40v27": "a prior edition",
    "top40-v27": "a prior edition",
    "top40v16": "a prior edition",
    "top40-v16": "a prior edition",
    "top40v14": "a prior edition",
    "top40v13": "a prior edition",
    "top40v12": "a prior edition",
    "top40v11": "a prior edition",
    "V51-REFLECTION": "organizer post-mortem document",
    "V49-REFLECTION": "organizer post-mortem document",
    "V36-REFLECTION": "organizer post-mortem document",
    "NEXT-EDITION": "organizer improvement blueprint",
    "research_ledger": "the organizer ledger",
    "V57-REFLECTION": "organizer post-mortem document",
    "V56-REFLECTION": "organizer post-mortem document",
    "V56-HOLDOUT": "sealed-window reveal document",
    "V55-REFLECTION": "organizer post-mortem document",
    "burned": "sealed-window disclosure",
    "post-mortem": "organizer outcome narrative",
    "zero qualified": "prior-edition outcome",
    "0 survivors": "prior-edition outcome",
}
EDITION = re.compile(r"\bV(?!64\b\b)\d{2}\b")  # any prior edition token; V64 itself is allowed
# Pass-1 (reviewer F3): inside .py files a bare lowercase `v61`/`top40-v61` comment used to slip
# past both EDITION_LC (which demands a following identifier char, e.g. v61sdk) and EDITION (upper
# case only). Enumerated set, NOT a digit wildcard: v30 is a 30-day window variable, not an edition.
EDITION_BARE = re.compile(
    r"\bv(?:8|9|1[0-6]|27|36|4[0-9]|5[0-9]|60|61)\b"
)
# Calendar-relative fence: no sealed-span date may appear in a participant-visible artifact.
ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
# v53sdk-style lowercase identifiers, restricted to the real tournament lineage (v10-v57) and only
# when glued to an identifier tail; a bare "v30" (30-day vol variable) is NOT an edition mention.
EDITION_LC = re.compile(r"\bv(?!64\b)(1[0-9]|2[0-9]|3[0-9]|4[0-9]|5[0-9]|6[0-3])[A-Za-z_]")
TEAM_REF = re.compile(r"\bteam-\d+\b")  # any lane naming (participant-blindness law 1)
# lowercase prose edition mentions in DOCS ("the v56 holdout revealed...") — code files keep the
# glued-identifier rule so v30-style variables don't false-fire (pass-3 LOW).
EDITION_DOC = re.compile(r"\bv(?!64\b\b)\d{2}\b")
# in CODE files the bare pattern false-fires on variables (v30 vol); require edition PROSE there
EDITION_PROSE = re.compile(
    r"\bv(?!64\b\b)\d{2}\b\s+(?:field|holdout|catchup|edition|books?|revealed|closed|rounds?|"
    r"design|era|outcomes?|results?|reports?|survivors?|disclosed|final)",
    re.I,
)
# organizer-side identifiers and macros naming a dead edition are organizer knowledge (pass-5 F7)
EDITION_CODEID = re.compile(
    r"(?:calibrate|paper|holdout|after_round|build|export|check_edition|run|audit)_v(?!64\b\b)\d{2}\b"
    r"|\bV(?!64\b\b)\d{2}_[A-Z]{3,}\b"
)
# numeric field/outcome shapes: 3/12, 12/12, 36/36, "3 of 12 books", "0 survivors"
# field-size fractions only (12-team roster, 36 rounds); 5/8 POSITIVE FOLDS is a published
# criterion, not an outcome (pass-2 audit FP).
OUTCOME = re.compile(r"\b\d{1,2}/(?:12|36)\b|\b\d+ of \d+ (?:books|teams|families)\b|0 survi\w*|sealed-window reveal", re.I)


def _fence_dates(design_path: Path):
    """Calendar-relative sealed fences from the frozen design (organizer-side file).

    V64 wall geography: the sealed band starts at the WALL (training.end), not at
    development.start — under V64 development coincides with the visible slice, so its
    dates are public and a development.start-based fence would flag every lawful kit date.
    The band (training.end, catchup.end] is what no participant-visible file may name.
    """
    cal = json.loads(design_path.read_text())["calendar"]
    return (cal["training"]["end"][:10], cal["training"]["end"][:10],
            cal["catchup"]["end"][:10])


def _next_day(d: str) -> str:
    import datetime as _dt

    return (_dt.date.fromisoformat(d) + _dt.timedelta(days=1)).isoformat()


def _scan_text(text: str, label: str, problems: list[str], *, code: bool,
               date_low: "tuple[str, str] | None") -> None:
    """Every content rule in one place: kit files and lane feedback artifacts share it."""
    doc_checks = [(EDITION_LC, "prior-edition lowercase identifier"),
                  (EDITION_PROSE, "prior-edition prose in code"),
                  (EDITION_CODEID, "prior-edition code identifier/macro"),
                  (TEAM_REF, "prior lane naming"),
                  (OUTCOME, "prior-edition numeric outcome")]
    if code:
        # Pass-1 (reviewer F3): bare lowercase v61-style tokens only count inside code text, so
        # window-size variables (v30) in prose cannot false-block the audit.
        doc_checks.insert(0, (EDITION_BARE, "bare prior-edition token in code"))
    else:
        doc_checks.insert(0, (EDITION_DOC, "prior-edition prose"))
    for pat, reason in doc_checks:
        m = pat.search(text)
        if m:
            problems.append(f"{label}: {reason}: {m.group(0)!r}")
    for token, reason in FORBIDDEN.items():
        if token in text:
            problems.append(f"{label}: contains {token!r} - {reason}")
    for match in EDITION.finditer(text):
        problems.append(f"{label}: names another edition {match.group(0)!r}")
    if date_low:
        lo, hi = date_low
        for m in ISO_DATE.finditer(text):
            d = m.group(1)
            # The sealed tape spans lo..hi; dates past catch-up end are wall clock (field runs in
            # December 2026), not tape references — they must not false-block the audit.
            if d >= lo and d <= hi:
                problems.append(
                    f"{label}: sealed-span date {d!r} (fence {lo}..{hi})")
        # Pass-2 (task-2 audit hardening): the same day written in another form is the same
        # leak. Compact YYYYMMDD and epoch seconds are normalized before fencing.
        import datetime as _dt
        for m in re.finditer(r"\b((?:19|20)\d{6})\b", text):
            try:
                d = _dt.datetime.strptime(m.group(1), "%Y%m%d").date().isoformat()
            except ValueError:
                continue
            if lo <= d <= hi:
                problems.append(
                    f"{label}: sealed-span date {m.group(1)!r} (compact form, fence {lo}..{hi})")
        for m in re.finditer(r"\b(1\d{9})\b", text):
            d = _dt.datetime.fromtimestamp(int(m.group(1)), _dt.timezone.utc).date().isoformat()
            if lo <= d <= hi:
                problems.append(
                    f"{label}: sealed-span date {m.group(1)!r} (epoch form, fence {lo}..{hi})")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("kit", type=Path)
    parser.add_argument("--design", type=Path,
                        default=Path(__file__).resolve().parents[1]
                        / "tournament/top40-v64/design.json",
                        help="frozen design used to derive the sealed-span date fence")
    parser.add_argument("--no-dates", action="store_true",
                        help="skip the calendar fence (pre-freeze designs only)")
    parser.add_argument("--feedback", type=Path, action="append", default=[],
                        help="lane feedback.json/md artifacts to audit too (training fence)")
    args = parser.parse_args()
    kit = args.kit.resolve()
    problems: list[str] = []
    dev_start = train_end = catchup_end = None
    if not args.no_dates and args.design.is_file():
        dev_start, train_end, catchup_end = _fence_dates(args.design)

    entries = sorted(kit.rglob("*"))
    for path in entries:
        relative = path.relative_to(kit)
        if path.is_symlink():
            problems.append(f"{relative}: symlink")
            continue
        if path.is_dir():
            if path.name in {"__pycache__", ".git", ".pytest_cache"}:
                problems.append(f"{relative}: organizer build residue directory")
            continue
        if path.suffix in {".pyc", ".pyo"}:
            problems.append(f"{relative}: compiled bytecode (embeds organizer paths)")

    files = [path for path in entries if path.is_file() and not path.is_symlink()]
    for path in files:
        relative = path.relative_to(kit)
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            problems.append(f"{relative}: not UTF-8 text (cannot be reviewed)")
            continue
        _scan_text(
            text, str(relative), problems, code=path.suffix == ".py",
            date_low=(_next_day(dev_start), catchup_end) if dev_start else None,
        )

    for fb in args.feedback or []:
        paths = [fb] if fb.is_file() else [p for p in sorted(fb.rglob("*")) if p.is_file()]
        for path in paths:
            if path.suffix not in {".json", ".md"}:
                continue
            # A lane artifact may name training dates and its own measured_at wall clock; the
            # band (training.end, catchup.end] is the tape — nothing lawful lives there for it.
            _scan_text(
                path.read_text(), f"feedback:{path.relative_to(kit) if kit in path.parents else path}",
                problems, code=False,
                date_low=(_next_day(train_end), catchup_end) if train_end and catchup_end else None,
            )

    manifest = json.loads((kit / "manifest.json").read_text())
    declared = set(manifest["files"]) | {"manifest.json"}
    present = {str(path.relative_to(kit)) for path in files}
    if present != declared:
        problems.append(
            f"file set differs from the manifest: extra {sorted(present - declared)}, "
            f"missing {sorted(declared - present)}"
        )

    print(f"kit:      {kit}")
    print(f"identity: {manifest.get('identity', '?')[:32]}")
    print(f"files:    {len(files)}")
    print()
    if problems:
        print(f"FAILED: {len(problems)} leakage finding(s)")
        for problem in sorted(set(problems)):
            print("  -", problem)
        return 1
    print("PASSED: no organizer material, no bytecode, file set matches the manifest")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
