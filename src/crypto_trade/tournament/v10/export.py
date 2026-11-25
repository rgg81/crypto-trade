"""A separately built V10 participant kit from an exact source allowlist."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import stat
from pathlib import Path

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.export import SDK_FILES
from crypto_trade.tournament.v9.participant_docs import API_DOC

from .paths import private_root
from .plan import sha256
from .policy import DATA_FEATURES, ENGINE_POLICY, ROOT, policy_identity

FILES = frozenset(
    {
        *("t10sdk/" + name for name in SDK_FILES),
        "t10eda.py",
        "t10",
        "bin/t10",
        "docs/API.md",
        "docs/WORKFLOW.md",
        "docs/RULES.md",
    }
)


def public_source(text):
    text = text.replace(
        "Teams import it as ``t9sdk``. The organizer runs the same files as\n"
        "``crypto_trade.tournament.v9.sdk``, so every import inside the package is relative.",
        "Every import inside this standalone SDK is relative.",
    ).replace("``crypto_trade``", "organizer packages")
    text = (
        "\n".join(
            line
            for line in text.splitlines()
            if not line.startswith(("# Forked from ", "# Organizer note:"))
        )
        + "\n"
    )
    for old, new in (
        ("top40-v9", "top40-v10"),
        ("t9sdk", "t10sdk"),
        ("t9eda", "t10eda"),
        ("T9_", "T10_"),
        (".t9-host", ".t10-host"),
        ("/t9/", "/t10/"),
        ("V9", "V10"),
        ("t9 ", "t10 "),
    ):
        text = text.replace(old, new)
    # Preserve the RNG domain shared by the host and worker ABI.
    text = text.replace('WEEK_RNG_TAG = "t10sdk/week-rng/1"', 'WEEK_RNG_TAG = "t9sdk/week-rng/1"')
    return text


def export_kit(destination, *, python, limits, outer, synthetic=False):
    destination = private_root(destination, synthetic=synthetic)
    if not synthetic and not destination.is_relative_to(Path.home() / ".top40v10-stage/kits"):
        raise ValueError("participant kits must be built outside the organizer checkout")
    python = Path(python)
    if not python.is_absolute() or destination.exists():
        raise ValueError("a fresh kit destination and absolute pinned interpreter are required")
    if any(char in str(python) for char in ("\n", "\r", "\0")) or (
        not synthetic and python != Path.home() / ".top40v10-stage/venv/bin/python"
    ):
        raise ValueError("participant interpreter must use the pinned V10 stage path")
    source = ROOT / "src/crypto_trade/tournament/v9"
    content = {
        "t10sdk/" + name: public_source((source / "sdk" / name).read_text()) for name in SDK_FILES
    }
    content["t10eda.py"] = public_source((source / "eda.py").read_text())
    content["docs/API.md"] = public_source(API_DOC)
    content["docs/WORKFLOW.md"] = (
        "# V10 research workflow\n\n"
        "Use t10 budget for authoritative shared counters. Across all rounds, the team has "
        f"{limits.active_seconds} active seconds and "
        f"{limits.configurations} configuration tickets. "
        + (
            "Input/output tokens are metered, including cached input, with no aggregate ceiling. "
            if limits.tokens is None
            else f"The aggregate input/output ceiling is {limits.tokens} tokens; "
            "cached input counts. "
        )
        + "Handoffs, "
        "retries and new rounds do not reset these totals. Unknown usage remains reserved.\n\n"
        f"Each research round allows at most {limits.round_seconds} active seconds. "
        "A new round has its own clock within the cumulative edition allowance. Only the final "
        "round's frozen main can enter future selection; earlier rounds remain research history. "
        "Your own prior-round files and allowlisted feedback are in previous-round/ "
        "when present.\n\n"
        "Use t10 preregister with the schema printed by t10 preregister --schema. Describe "
        "the economic mechanism, who pays, why it persists and its expected failure conditions "
        "in the hypothesis; specify a falsifier. Preregister four material robustness changes "
        "and two ablations before feedback. Research and Engineer share one lane and budget.\n\n"
        "Use t10 validate for structural checks and t10 evaluate for metered baseline/main "
        "feedback. Freeze a completed identity with t10 freeze. Diagnostics run after main "
        "freeze without further tuning. All rounds stop before organizer-only outer selection. "
        "No revision follows outer feedback. A final field freezes before final evaluation. "
        "Before any reserved future observations, the organizer may offer one documented final "
        "selection review from your own already evaluated round2 mains. It uses only remaining "
        "round2 time and edition tickets, permits no new strategy/source and preserves original "
        "frozen outcomes. All qualification gates stay unchanged.\n"
        "Zero qualifiers is valid; outer selection alone is not final economic qualification.\n"
        "\nThe fixed data scope includes hourly trade prices and volume, marks, actual funding, "
        "contract lives, causal Top-40 membership and notices with minute exit quotes. "
        "Open interest is not collected for V10; its SDK fields are unavailable (NaN). "
        "Do not substitute invented open interest values or assume historical coverage.\n"
    )
    evidence = ENGINE_POLICY.evidence
    content["docs/WORKFLOW.md"] += (
        "\n## Qualification and score\n\n"
        "A main needs positive net growth at both normal and double costs, no account halt, "
        "no invalid weeks, and passing integrity/provenance checks. "
        f"Hourly account drawdown must be strictly below {evidence.governor_drawdown:.0%}; "
        f"annualized one-way realized turnover must be at most {evidence.annual_turnover:g}; "
        f"annualized fill-expense drag must be at most {evidence.annual_fill_cost_1x:.0%} "
        f"at normal costs and {evidence.annual_fill_cost_2x:.0%} at double costs.\n\n"
        "Score = min(CAGR_1x, CAGR_2x) / "
        f"max(max(hourly_drawdown_1x, hourly_drawdown_2x), {evidence.ranking_drawdown_floor:g}). "
        "All four distinct preregistered robustness variants must pass the same development "
        f"gates and each retain at least {evidence.minimum_robustness_score_ratio:.0%} "
        "of the main score. Their controls must be active in the source. The two ablations "
        "test the declared components; they need not retain the main's performance. "
        "These frozen checks follow main submission, so use training diagnostics to design "
        "stable mechanisms before freezing. Within a round, main freeze ends tuning; "
        "a later authorized research round has its own allocation.\n\n"
        "Future selection also applies the declared chronological block-loss, "
        "leave-best-block-out and positive multiplicity-adjusted confidence-bound tests "
        "at both costs. Development performance is consumed research evidence, "
        "not independent or final economic qualification.\n"
    )
    public = {
        key: dataclasses.asdict(getattr(ENGINE_POLICY, key))
        for key in ("limits", "universe", "costs", "lifecycle", "runtime")
    }
    public.update(
        research=dataclasses.asdict(limits),
        outer=dataclasses.asdict(outer),
        data_features=DATA_FEATURES,
        open_interest="not_collected",
        outer_field_error=ENGINE_POLICY.evidence.field_error,
        qualification={
            key: getattr(evidence, key)
            for key in (
                "governor_drawdown",
                "annual_turnover",
                "annual_fill_cost_1x",
                "annual_fill_cost_2x",
                "ranking_drawdown_floor",
                "minimum_robustness_score_ratio",
            )
        },
    )
    content["docs/RULES.md"] = (
        "# V10 executable rules\n\n```json\n" + json.dumps(public, indent=2) + "\n```\n"
    )
    launcher = (
        f"#!{python}\nimport sys\nfrom pathlib import Path\n"
        "sys.path.insert(0,str(Path(__file__).resolve().parent))\n"
        "from t10sdk.client import main\nraise SystemExit(main())\n"
    )
    content["t10"] = launcher
    content["bin/t10"] = launcher.replace(".parent))", ".parents[1]))")
    destination.mkdir(parents=True, mode=0o700)
    for name, value in content.items():
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        path.chmod(0o555 if name in ("t10", "bin/t10") else 0o444)
    manifest = dict(
        schema="top40-v10-participant-kit-v1",
        edition="top40-v10",
        synthetic=synthetic,
        python=str(python),
        policy=policy_identity(limits, outer),
        files={name: hashlib.sha256(value.encode()).hexdigest() for name, value in content.items()},
    )
    atomic_json(destination / "manifest.json", manifest)
    (destination / "manifest.json").chmod(0o444)
    for path in sorted(destination.rglob("*"), reverse=True):
        if path.is_dir():
            path.chmod(0o555)
    destination.chmod(0o555)
    return digest(manifest)


def verify_kit(root, *, expected_policy=None, synthetic=False):
    root = private_root(root, synthetic=synthetic)
    manifest_path = root / "manifest.json"
    fd = os.open(manifest_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 65536:
            raise ValueError("kit manifest must be a bounded regular file without aliases")
        manifest = json.loads(stream.read(65537))
    if (
        manifest.get("schema") != "top40-v10-participant-kit-v1"
        or manifest.get("edition") != "top40-v10"
        or manifest.get("synthetic") is not synthetic
        or set(manifest.get("files", ())) != FILES
        or expected_policy is not None
        and manifest.get("policy") != expected_policy
    ):
        raise ValueError("V10 kit schema, policy or allowlist changed")
    sha256(manifest["policy"])
    entries = list(root.rglob("*"))
    expected_dirs = {
        str(parent) for name in FILES for parent in Path(name).parents if str(parent) != "."
    }
    if {str(path.relative_to(root)) for path in entries if path.is_dir()} != expected_dirs or {
        str(path.relative_to(root)) for path in entries if path.is_file()
    } != FILES | {"manifest.json"}:
        raise ValueError("unallowlisted participant artifact")
    for path in (root, *entries):
        info = path.lstat()
        if (
            path.is_symlink()
            or info.st_mode & 0o222
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            or path.is_file()
            and info.st_nlink != 1
        ):
            raise ValueError("participant kit must be immutable without aliases")
        if path.is_file() and path != manifest_path:
            name = str(path.relative_to(root))
            if hashlib.sha256(path.read_bytes()).hexdigest() != manifest["files"][name]:
                raise ValueError("participant kit content changed")
    return digest(manifest)
