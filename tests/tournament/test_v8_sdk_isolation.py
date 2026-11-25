"""SDK isolation: ``v8/sdk`` ships verbatim to every team kit as the top-level package ``t8sdk``.

So it may import only the standard library, numpy, pandas and pyarrow, never ``crypto_trade``; every
intra-package import must be relative and stay inside the package. The scan is static (``ast``); the
copy test proves the same thing dynamically by importing a verbatim copy while ``crypto_trade``
imports are blocked. The worker modules Task 16 adds to ``sdk/`` are scanned too, which is why
``os``, ``sys``, ``io`` and friends are allowed here. Strategies are restricted separately, by the
source review of Task 18.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SDK_DIR = ROOT / "src" / "crypto_trade" / "tournament" / "v8" / "sdk"

ALLOWED_ROOTS = frozenset(
    {
        "__future__",
        "dataclasses",
        "typing",
        "math",
        "collections",
        "enum",
        "functools",
        "itertools",
        "numpy",
        "pandas",
        "pyarrow",
        "json",
        "struct",
        "sys",
        "os",
        "io",
        "traceback",
        "time",
        "resource",
        "signal",
        "importlib",
        "pathlib",
    }
)
# Standard-library modules one SDK module alone may import (Task 16): t8sdk.landlock makes the
# Landlock system calls with ctypes and names a refusal by its errno (R-WORKER-LANDLOCK); t8sdk.rpc
# hashes the week's universe into its generator's seed (R-RNG-FROM-DATA); t8sdk.worker registers
# the strategy's source for tracebacks (R-STRATEGY-IDENTITY).
MODULE_ROOTS = {
    "landlock.py": frozenset({"ctypes", "errno"}),
    "rpc.py": frozenset({"hashlib"}),
    "worker.py": frozenset({"linecache"}),
}

PUBLIC_NAMES = (
    "Book",
    "Position",
    "Member",
    "BookLimits",
    "WeekContext",
    "WeeklyStrategy",
    "BAR_FIELDS",
    "OI_FIELDS",
    "VIOLATION_CODES",
    "validate_book",
    "violations",
    "BookInvalid",
    "Violation",
    "make_valid",
    "stop_from_vol",
    "resample_ohlcv",
    "log_returns",
    "realized_vol",
    "ewm_vol",
    "xs_rank",
    "xs_zscore",
    "winsorize",
    "funding_annualised",
)


def import_findings(
    source: str, filename: str = "<source>", allowed: frozenset[str] = ALLOWED_ROOTS
) -> list[str]:
    """Every import in ``source`` that would break the SDK once it ships alone as ``t8sdk``;
    ``allowed`` is the file's allowlist of top-level modules."""

    findings = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Import):
            modules = [(alias.name, 0) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [(node.module or "", node.level)]
        else:
            continue
        for module, level in modules:
            where = f"{filename}:{node.lineno}"
            root = module.split(".")[0]
            if level > 1:
                findings.append(f"{where}: relative import leaves the package: {module}")
            elif level == 0 and root == "crypto_trade":
                findings.append(f"{where}: imports crypto_trade: {module}")
            elif level == 0 and root not in allowed:
                findings.append(f"{where}: imports {module}, outside the SDK allowlist")
    return findings


def test_the_scan_flags_every_kind_of_escape():
    source = "\n".join(
        [
            "import crypto_trade.tournament.v8.policy",
            "from crypto_trade import tournament",
            "from ..policy import POLICY",
            "import requests, numpy",
            "from scipy import stats",
            "from collections.abc import Sequence",
            "from .api import Book",
            "from . import helpers",
        ]
    )
    flagged_lines = sorted(int(f.split(":")[1]) for f in import_findings(source))
    assert flagged_lines == [1, 2, 3, 4, 5]


def test_sdk_imports_only_the_allowlist():
    files = sorted(SDK_DIR.rglob("*.py"))
    assert {"__init__.py", "api.py", "validate.py", "helpers.py"} <= {path.name for path in files}
    findings = [
        finding
        for path in files
        for finding in import_findings(
            path.read_text(),
            str(path.relative_to(ROOT)),
            ALLOWED_ROOTS | MODULE_ROOTS.get(path.name, frozenset()),
        )
    ]
    assert findings == []


def test_only_landlock_may_import_ctypes_and_errno():
    source = "import ctypes\nimport errno\n"
    assert len(import_findings(source, "sdk/helpers.py")) == 2
    assert (
        import_findings(source, "sdk/landlock.py", ALLOWED_ROOTS | MODULE_ROOTS["landlock.py"])
        == []
    )
    users = sorted(
        path.name
        for path in SDK_DIR.rglob("*.py")
        if {"ctypes", "errno"}
        & {f.split(": imports ")[-1].split(",")[0] for f in import_findings(path.read_text())}
    )
    assert users == ["landlock.py"]


def test_each_scoped_import_stays_in_its_module():
    for owner, roots in MODULE_ROOTS.items():
        assert not roots & ALLOWED_ROOTS, owner  # scoped, not allowed everywhere as well
        for root in roots:
            assert len(import_findings(f"import {root}\n", "sdk/helpers.py")) == 1
            users = sorted(
                path.name
                for path in SDK_DIR.rglob("*.py")
                if root
                in {
                    f.split(": imports ")[-1].split(",")[0]
                    for f in import_findings(path.read_text())
                }
            )
            assert users == [owner], root


IMPORT_COPY = """
import sys

class BlockCryptoTrade:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] == "crypto_trade":
            raise ImportError(f"t8sdk must not import {name}")
        return None

sys.meta_path.insert(0, BlockCryptoTrade())

import t8sdk
from t8sdk import *  # every name in __all__ must resolve

copy_root, names = sys.argv[1], sys.argv[2].split(",")
assert t8sdk.__file__.startswith(copy_root), t8sdk.__file__
assert t8sdk.Book.__module__ == "t8sdk.api", t8sdk.Book.__module__
unexported = sorted(set(names) - set(t8sdk.__all__))
assert not unexported, unexported

universe = [f"S{i:02d}USDT" for i in range(1, 13)]
scores = {s: float(i + 1) for i, s in enumerate(universe)}
book = t8sdk.make_valid(scores, universe, n=10, stops=0.1)
assert t8sdk.validate_book(book, universe, t8sdk.BookLimits()) == book
try:
    t8sdk.make_valid({s: 1.0 for s in universe[:9]}, universe[:9], n=10, stops=0.1)
except t8sdk.BookInvalid as exc:
    assert [v.code for v in exc.violations] == ["TOO_FEW"], exc.violations
else:
    raise AssertionError("nine names made a ten-name book")

leaked = sorted(m for m in sys.modules if m.split(".")[0] == "crypto_trade")
assert not leaked, leaked
print("t8sdk-ok")
"""


def test_a_verbatim_copy_works_as_t8sdk(tmp_path):
    shutil.copytree(SDK_DIR, tmp_path / "t8sdk", ignore=shutil.ignore_patterns("__pycache__"))
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "PYTHONHASHSEED": "0"}
    argv = [sys.executable, "-B", "-s", "-c", IMPORT_COPY, str(tmp_path), ",".join(PUBLIC_NAMES)]
    done = subprocess.run(
        argv, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "t8sdk-ok"
