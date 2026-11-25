"""A reviewed Git-free V13 kit from neutral SDK primitives and new participant rules.

No earlier kit, prompt, strategy, test, organizer note, roster, data or history is copied.
The transport and numerical SDK retain their reviewed protocol semantics; V13's client,
public policy, namespace, manifest and evidence workflow are separately built and pinned.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path

from crypto_trade.tournament.v9.artifacts import atomic_json, digest

from .contracts import registration_schema
from .design import validate_design
from .paths import private_root
from .policy import public_rules
from .runtime import ROOT, require_runtime
from .transport import RESPONSE_COMPLETION_ALLOWANCE_SECONDS, request_timeout_seconds

SDK_FILES = (
    "__init__.py",
    "api.py",
    "helpers.py",
    "validate.py",
    "identifiers.py",
    "rpc.py",
    "remote.py",
    "worker.py",
    "landlock.py",
    "research.py",
    "risk.py",
)


class _PublicSource(ast.NodeTransformer):
    def visit_Constant(self, node):
        if isinstance(node.value, str):
            node.value = node.value.replace("t9sdk.worker", "t13sdk.worker")
        return node

    def generic_visit(self, node):
        node = super().generic_visit(node)
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and not node.body
        ):
            node.body = [ast.Pass()]
        return node

    def visit_Expr(self, node):
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return None
        return self.generic_visit(node)


def _source(path):
    tree = _PublicSource().visit(ast.parse(path.read_text()))
    ast.fix_missing_locations(tree)
    return ast.unparse(tree) + "\n"


def _transport_contract(round_seconds):
    return dict(
        active_round_seconds=round_seconds,
        response_completion_allowance_seconds=RESPONSE_COMPLETION_ALLOWANCE_SECONDS,
        request_timeout_seconds=request_timeout_seconds(round_seconds),
    )


def _transport_source(round_seconds):
    tree = ast.parse((ROOT / "src/crypto_trade/tournament/v9/sdk/client.py").read_text())
    names = {
        "MAX_MESSAGE",
        "REQUEST_TIMEOUT",
        "MAILBOX_QUEUE_SIZE",
        "_mailbox_directory",
        "_mailbox_response",
        "_mailbox_request",
    }
    body = [
        node
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        or isinstance(node, ast.FunctionDef)
        and node.name in names
        or isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id in names for target in node.targets)
    ]
    for node in body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "REQUEST_TIMEOUT"
            for target in node.targets
        ):
            node.value = ast.Constant(request_timeout_seconds(round_seconds))
    module = ast.Module(body=body, type_ignores=[])
    for node in ast.walk(module):
        if isinstance(node, ast.Constant) and node.value == "top40-v9-mailbox-response-v1":
            node.value = "top40-v13-mailbox-response-v1"
    return ast.unparse(_PublicSource().visit(module)) + "\n"


def _training_source():
    tree = ast.parse((ROOT / "src/crypto_trade/tournament/v9/eda.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == "T9_TRAINING_DATA":
            node.value = "T13_TRAINING_DATA"
    return ast.unparse(_PublicSource().visit(tree)) + "\n"


def _write(root, name, content, files, mode=0o444):
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    target.chmod(mode)
    files[name] = hashlib.sha256(target.read_bytes()).hexdigest()


def export_kit(destination, *, design, python=None, synthetic=False):
    require_runtime()
    design = validate_design(design, require_frozen=not synthetic)
    destination = private_root(destination, synthetic=synthetic)
    if destination.resolve() != destination or destination.exists():
        raise ValueError("kit export requires a fresh real destination")
    if python is not None and Path(python) != ROOT / ".venv/bin/python":
        raise ValueError("kit construction uses this worktree's V13 Python only")
    if not synthetic and design["state"] != "frozen":
        raise ValueError("freeze V13 rules before participant export")
    destination.mkdir(parents=True, mode=0o700)
    files = {}
    sdk_source = ROOT / "src/crypto_trade/tournament/v9/sdk"
    for name in SDK_FILES:
        _write(destination, "t13sdk/" + name, _source(sdk_source / name), files)
    round_seconds = design["research_budget"]["active_seconds_per_round"]
    _write(destination, "t13sdk/transport.py", _transport_source(round_seconds), files)
    _write(destination, "t13sdk/client.py", _source(Path(__file__).with_name("client.py")), files)
    _write(destination, "t13data.py", _training_source(), files)
    _write(
        destination,
        "docs/GENERALIZATION.md",
        (ROOT / "tournament/top40-v13/PARTICIPANT-RULES.md").read_text(),
        files,
    )
    _write(
        destination,
        "docs/RULES.json",
        json.dumps(public_rules(design), indent=2, sort_keys=True, allow_nan=False) + "\n",
        files,
    )
    _write(
        destination,
        "docs/REGISTRATION.json",
        json.dumps(registration_schema(), indent=2, allow_nan=False) + "\n",
        files,
    )
    _write(
        destination,
        "docs/WORKFLOW.md",
        "# Registered research workflow\n\n"
        "Run t13 preregister --schema for the exact structural contract. Read the calibrated "
        "economic policy in docs/RULES.json.\n"
        "Each essential component needs every required comparison kind, chronological OOF period "
        "and cost view.\n"
        "The available additive endpoints are mean_net_return for forecasts, "
        "mean_downside_squared_return or mean_concentration for risk controls.\n"
        "Use increase for forecasts and decrease for risk controls. Current account comparisons "
        "use 24-hour outcomes, zero minimum information lag and volatility or gross-exposure "
        "risk matching.\n"
        "Hash source bytes with hashlib.sha256. Configuration identity is SHA256 of "
        "json.dumps(config,sort_keys=True,separators=(',',':'),allow_nan=False).encode().\n"
        "Comparators.json maps each test id to source (a local path) and configuration "
        "(an object); reuse the same three comparator bundles across required periods/costs.\n"
        "Robustness.json is a list of four source/configuration objects with the main source "
        "and distinct material parameter configurations.\n"
        "Run t13 evaluate SOURCE --configuration CONFIG --registration REGISTRATION "
        "--comparators COMPARATORS --robustness ROBUSTNESS --question QUESTION.\n"
        "The host commits the plan and completes every mandatory replay before feedback. "
        "It never accepts scalar backtest claims as host evidence.\n"
        "Freeze one eligible identity with t13 freeze, or stop early with t13 stop REASON. "
        "Role transfers and retries retain the original clocks and tickets.\n",
        files,
    )
    _write(
        destination,
        "docs/API.md",
        "# V13 deterministic strategy interface\n\n"
        "Import Book, Position, Feature, FeatureSet or PipelineStrategy from t13sdk.\n"
        "Define build_strategy(configuration), returning an object with decide(ctx).\n"
        "The context supplies universe, causal bars, funding, notices, previous_book and account.\n"
        "A fit(training) method is called only at the frozen causal refit cutoffs.\n"
        "Return a Book of Position(symbol,signed_weight,stop_distance), including an empty "
        "book when justified.\n"
        "The host owns prices, actual fills, pending exits, cash, funding, stops and risk "
        "governors.\n"
        "For offline research, from t13data import TrainingData; TrainingData() opens only "
        "the supplied clipped mount.\n"
        "Training panels use bar opening timestamps; features become available after their "
        "bar closes.\n"
        "Open-interest panels use explicit availability timestamps. Mature labels before fitting.\n"
        "Use t13 --help and read docs/RULES.json before feedback. No language model calls "
        "occur in trading.\n",
        files,
    )
    launcher = (
        "#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
        "sys.path.insert(0,str(Path(__file__).resolve().parent))\n"
        "from t13sdk.client import main\nraise SystemExit(main())\n"
    )
    _write(destination, "t13", launcher, files, mode=0o555)
    _write(
        destination, "bin/t13", launcher.replace(".parent))", ".parents[1]))"), files, mode=0o555
    )
    manifest = dict(
        schema="top40-v13-participant-kit-v1",
        edition="top40-v13",
        design=digest(design),
        classification="synthetic" if synthetic else "production_export",
        python_abi="3.13",
        dependency_lock=hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
        sdk_protocol_abi="retained-causal-weekly-v1",
        transport=_transport_contract(round_seconds),
        files=files,
        participant_strategy_included=False,
        git_history_included=False,
        readiness_evidence=False,
    )
    identity = digest(manifest)
    atomic_json(destination / "manifest.json", manifest | dict(identity=identity))
    (destination / "manifest.json").chmod(0o444)
    return identity


def verify_kit(root, *, design=None):
    root = Path(os.path.abspath(root))
    if root.resolve() != root:
        raise ValueError("participant kit requires a real path")
    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink() or manifest_path.stat().st_nlink != 1:
        raise ValueError("kit manifest requires a regular single-link file")
    manifest = json.loads(manifest_path.read_text())
    identity = manifest.pop("identity")
    if (
        manifest["schema"] != "top40-v13-participant-kit-v1"
        or manifest["edition"] != "top40-v13"
        or digest(manifest) != identity
    ):
        raise ValueError("V13 participant kit manifest changed")
    if design is not None and manifest["design"] != digest(validate_design(design)):
        raise ValueError("participant kit differs from the frozen V13 rules")
    round_seconds = (
        design["research_budget"]["active_seconds_per_round"]
        if design is not None
        else json.loads((root / "docs/RULES.json").read_text())["research_budget"][
            "active_seconds_per_round"
        ]
    )
    if manifest.get("transport") != _transport_contract(round_seconds):
        raise ValueError("V13 transport wait differs from the frozen active-round budget")
    public_files = {"t13sdk/" + name for name in SDK_FILES} | {
        "t13sdk/transport.py",
        "t13sdk/client.py",
        "t13data.py",
        "t13",
        "bin/t13",
        "docs/GENERALIZATION.md",
        "docs/API.md",
        "docs/RULES.json",
        "docs/REGISTRATION.json",
        "docs/WORKFLOW.md",
    }
    if set(manifest["files"]) != public_files:
        raise ValueError("participant kit escaped the reviewed public file allowlist")
    reviewed = {
        "t13sdk/" + name: _source(ROOT / "src/crypto_trade/tournament/v9/sdk" / name)
        for name in SDK_FILES
    }
    reviewed.update(
        {
            "t13sdk/transport.py": _transport_source(round_seconds),
            "t13sdk/client.py": _source(Path(__file__).with_name("client.py")),
            "t13data.py": _training_source(),
            "docs/GENERALIZATION.md": (
                ROOT / "tournament/top40-v13/PARTICIPANT-RULES.md"
            ).read_text(),
            "docs/REGISTRATION.json": json.dumps(registration_schema(), indent=2, allow_nan=False)
            + "\n",
        }
    )
    if design is not None:
        reviewed["docs/RULES.json"] = (
            json.dumps(public_rules(design), indent=2, sort_keys=True, allow_nan=False) + "\n"
        )
    if any(
        manifest["files"][name] != hashlib.sha256(value.encode()).hexdigest()
        for name, value in reviewed.items()
    ):
        raise ValueError(
            "participant SDK or public contract differs from the current reviewed source"
        )
    expected = set(manifest["files"]) | {"manifest.json"}
    entries = list(root.rglob("*"))
    if any(path.is_symlink() for path in entries):
        raise ValueError("participant kit contains a symlink alias")
    actual = {str(path.relative_to(root)) for path in entries if not path.is_dir()}
    if actual != expected:
        raise ValueError("participant kit contains missing or unreviewed files")
    for name, expected_hash in manifest["files"].items():
        path = root / name
        if (
            path.resolve() != path
            or not path.is_file()
            or path.stat().st_nlink != 1
            or not path.is_relative_to(root)
        ):
            raise ValueError("participant kit contains an alias or nonregular file")
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected_hash:
            raise ValueError("participant kit file changed")
    return identity
