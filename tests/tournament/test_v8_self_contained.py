"""Task 23: V8 is self-contained, and the SDK's literals are the policy's.

- **Imports** (global constraint "Self-contained v8"): every module under
  ``src/crypto_trade/tournament/v8/`` -- and every ``scripts/top40v8_*`` script -- imports
  ``crypto_trade`` only inside ``crypto_trade.tournament.v8``. Relative imports are resolved, and a
  literal ``importlib.import_module``/``__import__`` counts as an import. Third-party imports are
  numpy, pandas, pyarrow, httpx, scipy, sklearn and statsmodels; ``quantstats``, ``matplotlib`` and
  ``seaborn`` only in ``tearsheet.py`` (R-TEARSHEET-MPL).
- **Provenance** (R-PROVENANCE-UNTRACKED): forked code cites its source on one line, in one of two
  forms: ``# Forked from <path> @ <commit> (<what changed>)`` or
  ``# Forked from <absolute path> @ untracked:sha256:<12 hex> (...)`` / ``@ untracked:missing``.
- **Mirrored constants.** The SDK may not import the policy, so ``BookLimits``' defaults,
  ``DAYS_PER_YEAR`` and the lookback caps its docstrings state are literals; each must equal its
  ``POLICY`` value, because the generated API doc renders them.

The scanners here are tested on synthetic sources too, so a scanner that sees nothing cannot pass.
"""

from __future__ import annotations

import ast
import dataclasses
import re
import sys
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import sdk
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.sdk import helpers
from crypto_trade.tournament.v8.sdk.api import WeekContext
from crypto_trade.tournament.v8.sdk.rpc import DataRequestError

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
PACKAGE = "crypto_trade.tournament.v8"
V8 = SRC.joinpath(*PACKAGE.split("."))
SCRIPTS = tuple(sorted((ROOT / "scripts").glob("top40v8_*.py")))

THIRD_PARTY = frozenset({"numpy", "pandas", "pyarrow", "httpx", "scipy", "sklearn", "statsmodels"})
TEARSHEET_ONLY = frozenset({"quantstats", "matplotlib", "seaborn"})
TEARSHEET = "tearsheet.py"
DYNAMIC_IMPORTERS = frozenset({"import_module", "__import__"})

COMMIT = r"[0-9a-f]{7,40}"
UNTRACKED = r"untracked:(?:sha256:[0-9a-f]{12}|missing)"
# One line: "Forked from" (or a block's continuation "from"), the path, " @ ", the ref and the
# opening parenthesis of what changed.
CITATION = re.compile(r"^#\s+(?:Forked from|from) (?P<path>\S+) @ (?P<ref>\S+) \(")
FORKED = re.compile(r"^#\s+Forked from (?P<rest>.*)$")


# --------------------------------------------------------------------------------------------------
# the scanners


def module_name(path: Path) -> str:
    """The dotted module name of a file under ``src``."""

    parts = list(path.relative_to(SRC).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def imports(source: str, module: str | None, *, is_package: bool = False) -> list[tuple[int, str]]:
    """Every module ``source`` imports, as ``(line, absolute name)``: ``import`` and ``from``
    statements anywhere in the file (functions included, relative ones resolved against
    ``module``) and literal ``importlib.import_module``/``__import__`` calls. A relative import in
    a file with no package (a script) is reported as ``"<relative>"``."""

    tree = ast.parse(source)
    found: list[tuple[int, str]] = []
    package = (module if is_package else module.rpartition(".")[0]) if module else None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if not node.level:
                found.append((node.lineno, node.module or ""))
                continue
            if package is None:
                found.append((node.lineno, "<relative>"))
                continue
            parts = package.split(".")
            if node.level > 1:
                parts = parts[: len(parts) - (node.level - 1)]
            found.append((node.lineno, ".".join([*parts, *([node.module] if node.module else [])])))
        elif isinstance(node, ast.Call) and node.args:
            function = node.func
            name = (
                function.attr
                if isinstance(function, ast.Attribute)
                else getattr(function, "id", "")
            )
            first = node.args[0]
            if name in DYNAMIC_IMPORTERS and isinstance(first, ast.Constant):
                if isinstance(first.value, str):
                    found.append((node.lineno, first.value))
    return found


def outside_v8(name: str) -> bool:
    if name == "<relative>":
        return True
    inside = name == PACKAGE or name.startswith(PACKAGE + ".")
    return (name == "crypto_trade" or name.startswith("crypto_trade.")) and not inside


def foreign_imports(source: str, module: str | None, *, is_package: bool = False) -> list[str]:
    return [
        f"line {line}: {name}"
        for line, name in imports(source, module, is_package=is_package)
        if outside_v8(name)
    ]


def third_party(source: str, module: str, filename: str) -> list[str]:
    """Imports of a third-party root that is not allowed in ``filename``."""

    problems = []
    for line, name in imports(source, module, is_package=filename == "__init__.py"):
        root = name.split(".")[0]
        if root in sys.stdlib_module_names or root == "crypto_trade":
            continue
        allowed = THIRD_PARTY | (TEARSHEET_ONLY if filename == TEARSHEET else frozenset())
        if root not in allowed:
            problems.append(f"line {line}: {name}")
    return problems


def provenance_problems(text: str) -> list[str]:
    """Every provenance comment of ``text`` that is not in one of the two one-line forms.

    A citation -- ``Forked from <path> @ <ref> (`` or a block's continuation ``from <path> @ <ref>
    (`` -- names a commit (7 to 40 hex) or, for an untracked source, an absolute path at
    ``untracked:sha256:<12 hex>`` or ``untracked:missing``. A ``Forked from`` line with no
    citation is a narrative back-reference, allowed only to a source the file already cites."""

    lines = [line.strip() for line in text.splitlines()]
    cited: list[str] = []
    problems: list[str] = []
    for number, line in enumerate(lines, start=1):
        match = CITATION.match(line)
        if match is None:
            continue
        path, ref = match.group("path"), match.group("ref")
        cited.append(path)
        if re.fullmatch(COMMIT, ref):
            continue
        if re.fullmatch(UNTRACKED, ref):
            if not path.startswith("/"):
                problems.append(f"line {number}: an untracked source needs its absolute path")
            continue
        problems.append(f"line {number}: {ref!r} is neither a commit nor an untracked digest")
    for number, line in enumerate(lines, start=1):
        forked = FORKED.match(line)
        if forked is None or CITATION.match(line):
            continue
        source = forked.group("rest").split()[0].rstrip(":,.;") if forked.group("rest") else ""
        if not source or not any(path.endswith(source) for path in cited):
            problems.append(f"line {number}: 'Forked from' without '<path> @ <ref> (' on one line")
    return problems


def v8_files() -> list[Path]:
    return sorted(path for path in V8.rglob("*.py") if "__pycache__" not in path.parts)


# --------------------------------------------------------------------------------------------------
# the scanners see what they must


@pytest.mark.parametrize(
    ("source", "module", "expected"),
    [
        ("import crypto_trade.tournament.v6.universe", "crypto_trade.tournament.v8.x", 1),
        ("from crypto_trade.tournament import v6", "crypto_trade.tournament.v8.x", 1),
        ("from crypto_trade.config import load", "crypto_trade.tournament.v8.x", 1),
        ("def f():\n    from crypto_trade import client\n", "crypto_trade.tournament.v8.x", 1),
        ("from ...v6 import invariance", "crypto_trade.tournament.v8.sdk.api", 1),
        ("from .. import policy", "crypto_trade.tournament.v8.sdk.api", 0),
        ("import importlib\nimportlib.import_module('crypto_trade.cli')", "crypto_trade.x.y", 1),
        ("__import__('crypto_trade.tournament.v6')", "crypto_trade.tournament.v8.x", 1),
        ("from crypto_trade.tournament.v8.policy import POLICY", "crypto_trade.tournament.v8.x", 0),
        ("from . import windows", "crypto_trade.tournament.v8.x", 0),
        ("from .windows import utc", None, 1),
    ],
)
def test_the_import_scan_catches_every_route_out_of_v8(source, module, expected) -> None:
    assert len(foreign_imports(source, module)) == expected


def test_the_third_party_scan_confines_the_tearsheet_libraries() -> None:
    source = "import quantstats\nimport matplotlib.pyplot as plt\nimport lightgbm\nimport json\n"
    assert len(third_party(source, f"{PACKAGE}.kit", "kit.py")) == 3
    assert third_party(source, f"{PACKAGE}.tearsheet", TEARSHEET) == ["line 3: lightgbm"]
    assert third_party("import numpy\nimport httpx\n", f"{PACKAGE}.kit", "kit.py") == []


ACCEPTED = (
    "# Forked from src/crypto_trade/tournament/v6/universe.py @ 0490bfd7 (what changed",
    "# Forked from /home/u/repo/src/a/b.py @ untracked:sha256:0123456789ab (what changed)",
    "# Forked from /home/u/repo/src/a/b.py @ untracked:missing (the file is gone)",
    "# Forked from src/x.py @ 0490bfd7 (one) and\n# from src/y.py @ 0490bfd7 (two)",
    "# Forked from src/v6/sandbox.py @ 0490bfd7 (x)\n#\n# Forked from v6/sandbox.py: a note",
)
REFUSED = (
    "# Forked from src/x.py (no ref at all)",
    "# Forked from src/x.py @ untracked (what changed)",
    "# Forked from /abs/x.py @ untracked:sha256:0123 (a short digest)",
    "# Forked from relative/x.py @ untracked:sha256:0123456789ab (an untracked relative path)",
    "# Forked from src/x.py @ HEAD (not a commit)",
    "# Forked from src/x.py @ 0490bfd7",
    "# Forked from src/x.py\n# @ 0490bfd7 (split over two lines)",
    "# Forked from src/x.py @ 0490bfd7 (x)\n# from src/y.py @ main (a bad continuation)",
    "# Forked from v6/other.py: a note citing nothing",
)


@pytest.mark.parametrize("text", ACCEPTED)
def test_the_provenance_check_accepts_both_forms(text) -> None:
    assert provenance_problems(text) == []


@pytest.mark.parametrize("text", REFUSED)
def test_the_provenance_check_refuses_anything_else(text) -> None:
    assert provenance_problems(text) != []


# --------------------------------------------------------------------------------------------------
# the tree


def test_the_scan_covers_the_package_and_the_scripts() -> None:
    names = {path.relative_to(V8).as_posix() for path in v8_files()}
    assert {"policy.py", "kit.py", "sdk/api.py", "tearsheet.py", "acquire/archives.py"} <= names
    assert "docs.py" in names  # Task 23's own module is held to the rule too
    assert len(SCRIPTS) >= 5


def test_no_v8_module_imports_crypto_trade_outside_v8() -> None:
    found = {}
    for path in v8_files():
        problems = foreign_imports(
            path.read_text(encoding="utf-8"),
            module_name(path),
            is_package=path.name == "__init__.py",
        )
        if problems:
            found[path.relative_to(ROOT).as_posix()] = problems
    for path in SCRIPTS:
        problems = foreign_imports(path.read_text(encoding="utf-8"), None)
        if problems:
            found[path.relative_to(ROOT).as_posix()] = problems
    assert found == {}


def test_third_party_imports_are_the_allowed_ones() -> None:
    found = {}
    for path in v8_files():
        problems = third_party(path.read_text(encoding="utf-8"), module_name(path), path.name)
        if problems:
            found[path.relative_to(ROOT).as_posix()] = problems
    assert found == {}


def test_every_provenance_comment_takes_one_of_the_two_forms() -> None:
    found = {}
    cited = 0
    for path in [*v8_files(), *SCRIPTS]:
        text = path.read_text(encoding="utf-8")
        cited += sum(1 for line in text.splitlines() if CITATION.match(line.strip()))
        problems = provenance_problems(text)
        if problems:
            found[path.relative_to(ROOT).as_posix()] = problems
    assert found == {}
    assert cited >= 20  # the forks exist: a scan that matched nothing would pass vacuously


def test_both_forms_are_in_use() -> None:
    refs = [
        match.group("ref")
        for path in v8_files()
        for line in path.read_text(encoding="utf-8").splitlines()
        if (match := CITATION.match(line.strip()))
    ]
    assert any(re.fullmatch(COMMIT, ref) for ref in refs)
    assert any(ref.startswith("untracked:sha256:") for ref in refs)


# --------------------------------------------------------------------------------------------------
# the SDK's literals are the policy's


def test_sdk_book_limits_equal_policy_limits() -> None:
    sdk_fields = [(f.name, f.type) for f in dataclasses.fields(sdk.BookLimits)]
    policy_fields = [(f.name, f.type) for f in dataclasses.fields(type(POLICY.limits))]
    assert sdk_fields == policy_fields
    assert dataclasses.asdict(sdk.BookLimits()) == dataclasses.asdict(POLICY.limits)


def test_sdk_days_per_year_equals_the_annualisation() -> None:
    assert helpers.DAYS_PER_YEAR == POLICY.scoring.annualisation_days


@pytest.mark.parametrize(
    "where",
    [WeekContext.__doc__, DataRequestError.__doc__],
    ids=["WeekContext", "DataRequestError"],
)
def test_sdk_docstrings_state_the_policy_lookback_caps(where) -> None:
    runtime = POLICY.runtime
    text = " ".join(where.split())
    for value, unit in (
        (runtime.max_lookback_hours, "hours"),
        (runtime.max_lookback_days, "days"),
        (runtime.max_lookback_weeks, "weeks"),
    ):
        assert f"{value} {unit}" in text, (value, unit)


def test_week_context_methods_state_the_policy_caps() -> None:
    runtime = POLICY.runtime
    for method in ("bars", "open_interest", "benchmark"):
        doc = " ".join(getattr(WeekContext, method).__doc__.split())
        assert f"{runtime.max_lookback_hours}" in doc, method
    assert f"{runtime.max_lookback_days}" in WeekContext.funding.__doc__
    assert f"{runtime.max_lookback_weeks}" in WeekContext.membership_history.__doc__
    assert f"{runtime.notices_window_weeks} weeks" in " ".join(WeekContext.notices.__doc__.split())
