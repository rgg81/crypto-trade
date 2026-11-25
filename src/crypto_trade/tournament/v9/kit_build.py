"""Compatibility facade for the explicit V9 participant allowlist."""

import json
import sys
from dataclasses import dataclass
from pathlib import Path

from .export import export_kit
from .export import verify_kit as check_kit

REPO_ROOT = Path(__file__).resolve().parents[4]
SRC_ROOT = REPO_ROOT / "src"
MANIFEST = "manifest.json"


class KitBuildError(ValueError):
    pass


@dataclass(frozen=True)
class KitManifest:
    kit_sha256: str
    files: dict
    modules: tuple = ()


def materialise(dest, *, docs=None, allow_dirty=False, python=None):
    try:
        identity = export_kit(dest, python=python or Path(sys.executable).absolute())
        manifest = json.loads((Path(dest) / MANIFEST).read_text())
        return KitManifest(identity, manifest["files"], tuple(manifest["files"]))
    except (ValueError, OSError) as error:
        raise KitBuildError(str(error)) from error


def verify_kit(dest):
    try:
        identity = check_kit(dest)
        manifest = json.loads((Path(dest) / MANIFEST).read_text())
        return KitManifest(identity, manifest["files"], tuple(manifest["files"]))
    except (ValueError, OSError) as error:
        raise KitBuildError(str(error)) from error
