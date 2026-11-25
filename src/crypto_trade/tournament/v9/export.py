"""Explicit Git-free participant allowlist, independent of the organizer import closure."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

from .artifacts import atomic_json, digest
from .policy import POLICY, policy_sha256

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
    "client.py",
)


def export_kit(destination, *, python):
    destination = Path(destination)
    if destination.exists():
        raise ValueError("kit export requires a fresh destination")
    if destination.is_symlink() or not Path(python).is_absolute():
        raise ValueError("explicit kit root and pinned Python required")
    source = Path(__file__).parent / "sdk"
    sdk = destination / "t9sdk"
    sdk.mkdir(parents=True, mode=0o755)
    files = {}
    for name in SDK_FILES:
        content = (source / name).read_text()
        # Origin paths belong to organizer provenance, not the participant library.
        content = (
            "\n".join(
                line for line in content.splitlines() if not line.startswith("# Forked from ")
            )
            + "\n"
        )
        target = sdk / name
        target.write_text(content)
        target.chmod(0o444)
        files["t9sdk/" + name] = hashlib.sha256(content.encode()).hexdigest()
    eda = (Path(__file__).parent / "eda.py").read_text()
    (destination / "t9eda.py").write_text(eda)
    (destination / "t9eda.py").chmod(0o444)
    files["t9eda.py"] = hashlib.sha256(eda.encode()).hexdigest()
    public_policy = {
        key: dataclasses.asdict(getattr(POLICY, key))
        for key in ("evidence", "limits", "universe", "costs", "lifecycle")
    }
    from .participant_docs import API_DOC, WORKFLOW_DOC

    rules = {
        "API.md": API_DOC,
        "WORKFLOW.md": WORKFLOW_DOC,
        "RULES.md": "# V9 executable mandate\n\n```json\n"
        + json.dumps(public_policy, indent=2)
        + "\n```\n",
    }
    docs = destination / "docs"
    docs.mkdir(mode=0o755)
    for name, content in rules.items():
        (docs / name).write_text(content)
        (docs / name).chmod(0o444)
        files["docs/" + name] = hashlib.sha256(content.encode()).hexdigest()
    launcher = (
        "#!" + str(python) + "\nimport sys\nfrom pathlib import Path\n"
        "sys.path.insert(0,str(Path(__file__).resolve().parent))\n"
        "from t9sdk.client import main\nraise SystemExit(main())\n"
    )
    (destination / "t9").write_text(launcher)
    (destination / "t9").chmod(0o555)
    files["t9"] = hashlib.sha256(launcher.encode()).hexdigest()
    (destination / "bin").mkdir(mode=0o755)
    bin_launcher = launcher.replace(".parent))", ".parents[1]))")
    (destination / "bin/t9").write_text(bin_launcher)
    (destination / "bin/t9").chmod(0o555)
    files["bin/t9"] = hashlib.sha256(bin_launcher.encode()).hexdigest()
    manifest = dict(
        schema="top40-v9-participant-kit-v1",
        files=files,
        policy=policy_sha256(),
        python=str(python),
        edition=POLICY.edition,
    )
    atomic_json(destination / "manifest.json", manifest)
    (destination / "manifest.json").chmod(0o444)
    for directory in (sdk, docs, destination / "bin", destination):
        directory.chmod(0o555)
    return digest(manifest)


def verify_kit(root):
    root = Path(root)
    manifest = json.loads((root / "manifest.json").read_text())
    if manifest["schema"] != "top40-v9-participant-kit-v1" or manifest["policy"] != policy_sha256():
        raise ValueError("kit policy or schema mismatch")
    paths = list(root.rglob("*"))
    if any(path.is_symlink() for path in paths):
        raise ValueError("symlinks are outside the participant allowlist")
    directories = {str(path.relative_to(root)) for path in paths if path.is_dir()}
    expected_directories = {
        str(parent)
        for name in manifest["files"]
        for parent in Path(name).parents
        if str(parent) != "."
    }
    if directories != expected_directories:
        raise ValueError("unallowlisted participant directory")
    actual = {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}
    if actual != set(manifest["files"]) | {"manifest.json"}:
        raise ValueError("unallowlisted kit artifact")
    for name, expected in manifest["files"].items():
        path = root / name
        if (
            path.is_symlink()
            or path.stat().st_mode & 0o222
            or hashlib.sha256(path.read_bytes()).hexdigest() != expected
        ):
            raise ValueError("kit artifact was modified")
    return digest(manifest)
