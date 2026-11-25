"""What this process loaded: the sha256 of each ``crypto_trade`` module's source as it was
imported (rulings R-FINGERPRINT-LIVE and R-PIPELINE-FINGERPRINT; re-review N7). Organizer-only.

The evaluator's and the decision pipeline's fingerprints compare three things: what a round was
evaluated or ranked with (journaled), what is on disk now, and what this process loaded. The last
is read here, never by re-reading a file later:

- **Under the import guard** (:func:`install`; the organizer CLIs import :mod:`loadguard` before
  any other v9 module): each ``crypto_trade`` module is compiled from the exact bytes read for it,
  and those bytes' sha256 is recorded (``RECORDED``) -- never from a ``.pyc``, so a stale
  bytecode file (an edit and a revert of the same size within one second: CPython checks only the
  mtime and the size) can never run while its source hashes as recorded. No bytecode is written,
  by this process or by the children that inherit its environment (``PYTHONDONTWRITEBYTECODE``).
- **Without it** (a library import, a test): a module's ``__spec__.origin`` is read once, the
  first time its digest is asked for -- for the evaluator, when ``evaluate`` is imported, right
  after ``official`` and its closure. The window between a module's import and that read (well
  under a second) is the residual the organizer record names (Task 31 section).

A module not imported yet has no loaded digest (``None``): it will be loaded from disk.
"""

from __future__ import annotations

import hashlib
import importlib.abc
import importlib.machinery
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from types import CodeType

PREFIX = "crypto_trade"
PACKAGE_ROOT = Path(__file__).resolve().parents[2]
RECORDED: dict[str, str] = {}  # module -> sha256 of the bytes it was compiled from (the guard)
_READ: dict[str, str] = {}  # module -> sha256 of its __spec__.origin, read once (no guard)


class _SourceOnlyLoader(importlib.machinery.SourceFileLoader):
    """Compile a module from the bytes read for it, and record their sha256: never a ``.pyc``."""

    def get_code(self, fullname: str) -> CodeType:
        path = self.get_filename(fullname)
        data = self.get_data(path)
        RECORDED[fullname] = hashlib.sha256(data).hexdigest()
        return self.source_to_code(data, path)  # type: ignore[return-value]


class _Guard(importlib.abc.MetaPathFinder):
    """Route every ``crypto_trade`` source module through :class:`_SourceOnlyLoader`."""

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: object = None
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname != PREFIX and not fullname.startswith(PREFIX + "."):
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)  # type: ignore[arg-type]
        if spec is None:
            return spec
        origin = Path(spec.origin).resolve() if isinstance(spec.origin, str) else None
        if (
            type(spec.loader) is not importlib.machinery.SourceFileLoader
            or origin is None
            or origin.suffix != ".py"
            or not origin.is_relative_to(PACKAGE_ROOT)
            or not origin.is_file()
        ):
            raise ImportError(
                f"guard refuses {fullname}: expected checkout source (.py) under "
                f"{PACKAGE_ROOT}, got {spec.origin!r}"
            )
        spec.loader = _SourceOnlyLoader(fullname, str(spec.origin))
        return spec


def install() -> None:
    """Install the guard first on ``sys.meta_path`` (once) and stop bytecode writes, here and in
    every child that inherits the environment. Modules imported before this are not recorded."""

    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    if not any(isinstance(finder, _Guard) for finder in sys.meta_path):
        sys.meta_path.insert(0, _Guard())


def installed() -> bool:
    """Whether the guard is on ``sys.meta_path``."""

    return any(isinstance(finder, _Guard) for finder in sys.meta_path)


def module_digest(name: str) -> str | None:
    """The sha256 of module ``name``'s source as this process loaded it: recorded by the guard,
    else its ``__spec__.origin`` read once (then remembered); ``None`` for a module not loaded."""

    if name in RECORDED:
        return RECORDED[name]
    if name in _READ:
        return _READ[name]
    origin = getattr(getattr(sys.modules.get(name), "__spec__", None), "origin", None)
    if not isinstance(origin, str) or not os.path.isfile(origin):
        return None  # not imported (or not from a file): it will be loaded from disk
    with open(origin, "rb") as handle:
        _READ[name] = hashlib.sha256(handle.read()).hexdigest()
    return _READ[name]


__all__ = ["PREFIX", "RECORDED", "install", "installed", "module_digest"]
