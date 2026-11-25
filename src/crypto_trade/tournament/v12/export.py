"""A separately built V12 participant kit from an exact source allowlist."""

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
        *("t12sdk/" + name for name in SDK_FILES),
        "t12eda.py",
        "t12",
        "bin/t12",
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
        ("top40-v9", "top40-v12"),
        ("t9sdk", "t12sdk"),
        ("t9eda", "t12eda"),
        ("T9_", "T12_"),
        (".t9-host", ".t12-host"),
        ("/t9/", "/t12/"),
        ("V9", "V12"),
        ("t9 ", "t12 "),
    ):
        text = text.replace(old, new)
    # Preserve the RNG domain shared by the host and worker ABI.
    text = text.replace('WEEK_RNG_TAG = "t12sdk/week-rng/1"', 'WEEK_RNG_TAG = "t9sdk/week-rng/1"')
    return text


def client_source(text):
    return text.replace(
        '    compare = commands.add_parser("compare")',
        '    checkpoint = commands.add_parser("checkpoint")\n'
        '    checkpoint.add_argument("identity")\n'
        '    compare = commands.add_parser("compare")',
    ).replace('if args.command == "freeze":', 'if args.command in ("freeze", "checkpoint"):')


def export_kit(destination, *, python, limits, outer, synthetic=False):
    destination = private_root(destination, synthetic=synthetic)
    if not synthetic and not destination.is_relative_to(Path.home() / ".top40v12-stage/kits"):
        raise ValueError("participant kits must be built outside the organizer checkout")
    python = Path(python)
    if not python.is_absolute() or destination.exists():
        raise ValueError("a fresh kit destination and absolute pinned interpreter are required")
    if any(char in str(python) for char in ("\n", "\r", "\0")) or (
        not synthetic and python != Path.home() / ".top40v12-stage/venv/bin/python"
    ):
        raise ValueError("participant interpreter must use the pinned V12 stage path")
    source = ROOT / "src/crypto_trade/tournament/v9"
    content = {
        "t12sdk/" + name: public_source((source / "sdk" / name).read_text()) for name in SDK_FILES
    }
    content["t12eda.py"] = public_source((source / "eda.py").read_text())
    content["docs/API.md"] = public_source(API_DOC)
    content["t12sdk/client.py"] = client_source(content["t12sdk/client.py"])
    content["docs/WORKFLOW.md"] = (
        "# V12 research workflow\n\n"
        "Use t12 budget for authoritative counters. You have two rounds of 3,600 active "
        "seconds, 7,200 cumulative active seconds and 24 distinct evaluations shared across "
        "both rounds. Tokens are metered without an aggregate ceiling. An exact valid cached "
        "evaluation consumes no additional ticket. Queue time and verified host faults do not "
        "create research time. Baseline, main, robustness and ablation evaluations share the "
        "ticket budget; a new main must leave six tickets for final diagnostics.\n\n"
        "Preregister a falsifiable economic mechanism, four material robustness variants and "
        "two ablations before performance feedback. Use t12 validate for structural checks, "
        "t12 evaluate for development measurements, and t12 checkpoint IDENTITY to run the "
        "registered diagnostics while research is still open. Checkpoints use your active "
        "time and tickets; they do not open holdout or catch-up. You can revise afterwards "
        "within the original budgets. Each evaluated source/configuration stays immutable. "
        "Use t12 freeze IDENTITY for the round's final submission; this ends revisions for "
        "that round. At time expiry without a submission, the host retains your best fully "
        "qualified checkpoint, then your best development main. Final host checks cannot "
        "supply another research allocation.\n\n"
        "Round two receives only your own prior work and development feedback. Your best "
        "fully qualified candidate from either round is retained using development evidence "
        "only. All research closes before the eight-team historical field is frozen. "
        "Holdout and catch-up are organizer-only: no access, feedback, tuning or candidate "
        "replacement follows their opening. Zero qualifiers is valid.\n\n"
        "Strategies must trade deterministically without LLMs, network access or external "
        "state. Freeze all seeds, feature definitions and causal refitting rules. Training "
        "labels must have matured at the fit cutoff; the label horizon is at most seven days. "
        "The authorized local mount contains earlier training only. Development performance "
        "is accessible exclusively through the host evaluator.\n\n"
        "Refit only at the declared causal cutoff using mature labels. Keep chronological folds. "
        "Portfolio results must survive changes to symbol names, input ordering, units "
        "and tied ranks. Use stable rank-based reductions, fixed seeds and missing-history "
        "behavior; dataframe column order or future-data edits must not alter earlier decisions. "
        "Record hypotheses, consumed feedback and your stopping reason in your own lane.\n\n"
        "Available features: hourly trade prices and volume, funding-event mark prices, "
        "actual funding, contract "
        "lives, causal Top-40 membership and notices with minute exit quotes. Open interest "
        "is unavailable (NaN); do not invent it.\n"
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
        "Use checkpoints before final submission to diagnose "
        "mechanism stability. Within a round, final main freeze ends tuning; "
        "a later authorized research round has its own allocation.\n\n"
        "Sealed historical holdout also applies the declared chronological block-loss, "
        "leave-best-block-out and positive multiplicity-adjusted confidence-bound tests "
        "at both costs. Development performance is consumed research evidence, "
        "not independent or final economic qualification. The confidence denominator stays eight.\n"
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
        "# V12 executable rules\n\n```json\n" + json.dumps(public, indent=2) + "\n```\n"
    )
    launcher = (
        f"#!{python}\nimport sys\nfrom pathlib import Path\n"
        "sys.path.insert(0,str(Path(__file__).resolve().parent))\n"
        "from t12sdk.client import main\nraise SystemExit(main())\n"
    )
    content["t12"] = launcher
    content["bin/t12"] = launcher.replace(".parent))", ".parents[1]))")
    destination.mkdir(parents=True, mode=0o700)
    for name, value in content.items():
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        path.chmod(0o555 if name in ("t12", "bin/t12") else 0o444)
    manifest = dict(
        schema="top40-v12-participant-kit-v1",
        edition="top40-v12",
        synthetic=synthetic,
        python=str(python),
        policy=policy_identity(limits, outer),
        rules=public,
        files={
            name: hashlib.sha256(value.encode()).hexdigest()
            for name, value in content.items()
            if not name.startswith("docs/")
        },
    )
    atomic_json(destination / "manifest.json", manifest)
    (destination / "manifest.json").chmod(0o444)
    documentation = dict(
        schema="top40-v12-documentation-v1",
        runtime=digest(manifest),
        policy=manifest["policy"],
        files={
            name: hashlib.sha256(value.encode()).hexdigest()
            for name, value in content.items()
            if name.startswith("docs/")
        },
    )
    atomic_json(destination / "documentation.json", documentation)
    (destination / "documentation.json").chmod(0o444)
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
        manifest.get("schema") != "top40-v12-participant-kit-v1"
        or manifest.get("edition") != "top40-v12"
        or manifest.get("synthetic") is not synthetic
        or set(manifest.get("files", ()))
        != {name for name in FILES if not name.startswith("docs/")}
        or expected_policy is not None
        and manifest.get("policy") != expected_policy
    ):
        raise ValueError("V12 kit schema, policy or allowlist changed")
    sha256(manifest["policy"])
    documentation_path = root / "documentation.json"
    if documentation_path.is_symlink() or documentation_path.stat().st_size > 65536:
        raise ValueError("documentation manifest must be bounded and unaliased")
    documentation = json.loads(documentation_path.read_text())
    if (
        documentation.get("schema") != "top40-v12-documentation-v1"
        or documentation.get("runtime") != digest(manifest)
        or documentation.get("policy") != manifest["policy"]
        or set(documentation.get("files", ()))
        != {name for name in FILES if name.startswith("docs/")}
    ):
        raise ValueError("documentation compatibility binding changed")
    entries = list(root.rglob("*"))
    expected_dirs = {
        str(parent) for name in FILES for parent in Path(name).parents if str(parent) != "."
    }
    if {str(path.relative_to(root)) for path in entries if path.is_dir()} != expected_dirs or {
        str(path.relative_to(root)) for path in entries if path.is_file()
    } != FILES | {"manifest.json", "documentation.json"}:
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
        if path.is_file() and path not in (manifest_path, documentation_path):
            name = str(path.relative_to(root))
            if (
                hashlib.sha256(path.read_bytes()).hexdigest()
                != (documentation if name.startswith("docs/") else manifest)["files"][name]
            ):
                raise ValueError("participant kit content changed")
    text = (root / "docs/RULES.md").read_text()
    try:
        rules = json.loads(text.split("```json\n", 1)[1].split("\n```", 1)[0])
    except (ValueError, IndexError) as error:
        raise ValueError("structured public rules are missing") from error
    if rules != manifest.get("rules"):
        raise ValueError("administrative documentation changed executable rules")
    return digest(manifest)
