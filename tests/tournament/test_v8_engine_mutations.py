"""Static gate: cash and quantities change only inside the engine's single fill primitive (spec §4).

V6 restated its forced-exit arithmetic in two places and the copies drifted. V8 routes every trade
through ``engine._fill``. This test walks the AST of ``engine.py`` and fails on any write to
``.cash`` or ``.quantity``, any insertion or removal of a holding, any ``Holding(...)`` built, and
any reflective write (``setattr``, ``__dict__``, ``vars``, ``dataclasses.replace``) outside the
allow-listed functions:

- ``_fill``: the fill primitive (cash, quantity, holdings);
- ``_charge_funding``: funding is a cashflow, not a trade, so it may touch cash and nothing else;
- ``_ruin``: ruin zeroes cash and clears the book;
- ``initial_state``: the flat start;
- ``from_json``: rebuilds holdings from a checkpoint.

The checker is first run on planted violations, so the gate is known to gate.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import crypto_trade.tournament.v8.engine as engine

ENGINE = Path(engine.__file__)

ATTRIBUTE_WRITES = {
    "_fill": {"cash", "quantity"},
    "_charge_funding": {"cash"},
    "_ruin": {"cash"},
    "initial_state": {"cash"},
}
HOLDINGS_CHANGES = {"_fill", "_ruin"}
HOLDING_BUILDERS = {"_fill", "from_json"}
GUARDED = {"cash", "quantity", "holdings"}
DICT_MUTATORS = {"pop", "popitem", "clear", "update", "setdefault", "__setitem__", "__delitem__"}


def _targets(node: ast.AST) -> list[ast.AST]:
    """Every assignment or deletion target of ``node``, with tuples and starred names unpacked."""

    if isinstance(node, ast.Assign):
        found = list(node.targets)
    elif isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.For, ast.AsyncFor, ast.comprehension)):
        found = [node.target]
    elif isinstance(node, ast.Delete):
        found = list(node.targets)
    elif isinstance(node, ast.withitem) and node.optional_vars is not None:
        found = [node.optional_vars]
    else:
        return []
    flat = []
    while found:
        target = found.pop()
        if isinstance(target, (ast.Tuple, ast.List)):
            found.extend(target.elts)
        elif isinstance(target, ast.Starred):
            found.append(target.value)
        else:
            flat.append(target)
    return flat


def _is_holdings(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "holdings"


def _call_name(func: ast.AST) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def violations(source: str) -> list[str]:
    """Every write to engine state that bypasses the allow-list, as ``line: what (in function)``."""

    found: list[str] = []

    def flag(node: ast.AST, function: str | None, what: str) -> None:
        found.append(f"line {node.lineno}: {what} (in {function or 'module scope'})")

    def visit(node: ast.AST, function: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            function = getattr(node, "name", "<lambda>")
        for target in _targets(node):
            if isinstance(target, ast.Attribute) and target.attr in {"cash", "quantity"}:
                if target.attr not in ATTRIBUTE_WRITES.get(function, set()):
                    flag(target, function, f"writes .{target.attr}")
            if _is_holdings(target) or (
                isinstance(target, ast.Subscript) and _is_holdings(target.value)
            ):
                if function not in HOLDINGS_CHANGES:
                    flag(target, function, "changes .holdings")
        if isinstance(node, ast.Call):
            name = _call_name(node.func)
            if (
                isinstance(node.func, ast.Attribute)
                and name in DICT_MUTATORS
                and _is_holdings(node.func.value)
                and function not in HOLDINGS_CHANGES
            ):
                flag(node, function, f"calls .holdings.{name}()")
            if name == "Holding" and function not in HOLDING_BUILDERS:
                flag(node, function, "builds a Holding")
            if name in {"setattr", "__setattr__"}:
                field = node.args[1] if len(node.args) > 1 else None
                if not (isinstance(field, ast.Constant) and field.value not in GUARDED):
                    flag(node, function, f"{name}() on a guarded or computed field")
            if name == "vars":
                flag(node, function, "vars()")
            if name == "replace" and {k.arg for k in node.keywords} & GUARDED:
                flag(node, function, "dataclasses.replace() of a guarded field")
        if isinstance(node, ast.Attribute) and node.attr == "__dict__":
            flag(node, function, "__dict__ access")
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(source), None)
    return found


PLANTED = {
    "augmented cash": "def rebalance(state):\n    state.cash -= 1.0\n",
    "quantity": "def step_hour(holding):\n    holding.quantity = 0.0\n",
    "tuple target": "def mark(a, b):\n    a.cash, b.other = 1.0, 2.0\n",
    "annotated": "def mark(state):\n    state.cash: float = 0.0\n",
    "module scope": "state.cash = 1.0\n",
    "nested in _fill": "def _fill(state):\n    def inner():\n        state.cash = 0.0\n",
    "funding quantity": "def _charge_funding(holding):\n    holding.quantity = 0.0\n",
    "holdings item": "def rebalance(state, s, h):\n    state.holdings[s] = h\n",
    "holdings del": "def step_hour(state, s):\n    del state.holdings[s]\n",
    "holdings pop": "def step_hour(state, s):\n    state.holdings.pop(s)\n",
    "holdings rebind": "def rebalance(state):\n    state.holdings = {}\n",
    "holding built": "def rebalance():\n    return Holding(1.0, 1, 90.0, 100.0, None)\n",
    "setattr": "def rebalance(state):\n    setattr(state, 'cash', 0.0)\n",
    "computed setattr": "def rebalance(state, name):\n    setattr(state, name, 0.0)\n",
    "object setattr": "def rebalance(h):\n    object.__setattr__(h, 'quantity', 0.0)\n",
    "dict": "def rebalance(state):\n    state.__dict__['cash'] = 0.0\n",
    "vars": "def rebalance(state):\n    vars(state)['cash'] = 0.0\n",
    "replace": "def rebalance(h):\n    return dataclasses.replace(h, quantity=0.0)\n",
}


@pytest.mark.parametrize("name", sorted(PLANTED))
def test_checker_catches_a_planted_violation(name):
    assert violations(PLANTED[name]), f"the gate missed: {name}"


def test_checker_accepts_the_allowed_writes():
    allowed = (
        "def _fill(state, holding, s):\n"
        "    state.cash -= 1.0\n"
        "    holding.quantity = 2.0\n"
        "    state.holdings[s] = Holding(1.0, 1, 90.0, 100.0, None)\n"
        "    state.holdings.pop(s, None)\n"
        "def _charge_funding(state):\n"
        "    state.cash -= 0.5\n"
        "def _ruin(state):\n"
        "    state.cash = 0.0\n"
        "    state.holdings.clear()\n"
        "def rebalance(state, holding):\n"
        "    holding.stop_price = 90.0\n"
        "    state.pending.clear()\n"
        "    setattr(holding, 'stop_price', 90.0)\n"
    )
    assert violations(allowed) == []


def test_engine_changes_cash_and_quantity_only_in_fill():
    found = violations(ENGINE.read_text())
    assert found == [], "\n".join(found)


def test_the_fill_primitive_really_writes_cash_and_quantity():
    """Guards the allow-list itself: a refactor that moved the writes elsewhere and left ``_fill``
    empty would otherwise pass for the wrong reason."""

    tree = ast.parse(ENGINE.read_text())
    functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    assert set(ATTRIBUTE_WRITES) | HOLDINGS_CHANGES | HOLDING_BUILDERS <= set(functions)
    written = {
        target.attr
        for node in ast.walk(functions["_fill"])
        for target in _targets(node)
        if isinstance(target, ast.Attribute)
    }
    assert {"cash", "quantity"} <= written
