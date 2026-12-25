"""A reviewed Git-free V64 kit from neutral SDK primitives and new participant rules.

No earlier kit, prompt, strategy, test, organizer note, roster, data or history is copied.
The transport and numerical SDK retain their reviewed protocol semantics; V64's client,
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

_RISK_SIZING = '''
def _target_gross(close, *, target, maximum_gross):
    """Scale equal weights to an annualised volatility target.

    A full-gross long-only crypto book draws down past the retained account governor during
    the 2022 bear market, halting the account and leaving every later fold with a measured
    risk of exactly zero. A halted comparator cannot be a risk-matched control, and a halted
    main is not a viable candidate, so every shipped template carries the same volatility
    discipline: size the book to a declared target instead of running full gross.
    """
    import numpy as np

    if not len(close.columns) or len(close) < 48:
        return maximum_gross
    # ctx.bars returns 1h bars, so hourly returns annualise by sqrt(24 * 365).
    hourly = np.log(close).diff().tail(7 * 24).mean(axis=1)
    volatility = float(hourly.std(ddof=1) * np.sqrt(24.0 * 365.0))
    if not np.isfinite(volatility) or volatility <= 0.0:
        return maximum_gross
    return float(min(maximum_gross, target / volatility))
'''

# The shipped template is repo source, not an exporter literal: a literal drifted from the
# template that was actually tested, and no build caught it. Read the same file the
# feasibility run measured.
STRATEGY_TEMPLATE = (
    (ROOT / "tournament/top40-v64/STRATEGY-TEMPLATE.py").read_text()
)

ABLATION_TEMPLATE = (
    '''"""Ablation comparator: equal-weight hold with no signal selection."""

import dataclasses
import numpy as np

from t62sdk import Book, make_valid, stop_from_vol
'''
    + _RISK_SIZING
    + '''

def build_strategy(configuration):
    count = int(configuration["positions"])
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 0.65))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))

    class EqualWeightHold:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            held = universe[:count]
            if not held:
                return Book(())
            close = ctx.bars("close", hours=32 * 24, symbols=held).dropna(axis=1, how="all")
            gross = _target_gross(close, target=target, maximum_gross=maximum_gross)
            scores = {symbol: 1.0 for symbol in held}
            limits = dataclasses.replace(ctx.limits, gross=min(ctx.limits.gross, max(gross, 0.05)))
            returns = np.log(close).diff()
            daily_vol = returns.tail(7 * 24).std() * np.sqrt(24.0)
            default_stop = float(np.clip(0.08, ctx.limits.min_stop, ctx.limits.max_stop))
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits).fillna(default_stop)
            return make_valid(
                scores, universe, n=len(held), stops=stops, limits=limits, weighting="equal"
            )

    return EqualWeightHold()
'''
)

SIMPLE_TEMPLATE = (
    '''"""Risk-matched simple comparator: fixed lookback momentum, equal weights."""

import dataclasses
import numpy as np

from t62sdk import Book, make_valid, stop_from_vol
'''
    + _RISK_SIZING
    + '''

def build_strategy(configuration):
    horizon = int(configuration["momentum_hours"])
    count = int(configuration["positions"])
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 0.65))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))

    class SimpleMomentum:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=horizon + 24, symbols=universe).dropna(
                axis=1, how="all"
            )
            if len(close) <= horizon or close.shape[1] < count:
                return Book(())
            score = (close.iloc[-1] / close.iloc[-1 - horizon] - 1.0).dropna()
            if len(score) < count:
                return Book(())
            ordered = score.sort_values(ascending=False)
            score = {
                symbol: float(len(ordered) - index)
                for index, symbol in enumerate(ordered.index)
            }
            rank = {symbol: index for index, symbol in enumerate(universe)}
            ranked = sorted(
                score.items(), key=lambda item: (-abs(item[1]), rank.get(item[0], len(rank)))
            )
            chosen = [symbol for symbol, _ in ranked[:count]]
            gross = _target_gross(
                close[chosen], target=target, maximum_gross=maximum_gross
            )
            limits = dataclasses.replace(ctx.limits, gross=min(ctx.limits.gross, max(gross, 0.05)))
            returns = np.log(close[chosen]).diff()
            daily_vol = returns.tail(7 * 24).std() * np.sqrt(24.0)
            default_stop = float(np.clip(0.08, ctx.limits.min_stop, ctx.limits.max_stop))
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits).fillna(default_stop)
            return make_valid(
                score, universe, n=count, stops=stops, limits=limits, weighting="equal"
            )

    return SimpleMomentum()
'''
)

NEGATIVE_TEMPLATE = (
    '''"""Negative control: invert trailing momentum, equal weights."""

import dataclasses
import numpy as np

from t62sdk import Book, make_valid, stop_from_vol
'''
    + _RISK_SIZING
    + '''

def build_strategy(configuration):
    horizon = int(configuration["momentum_hours"])
    count = int(configuration["positions"])
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 0.65))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))

    class InvertedMomentum:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=horizon + 24, symbols=universe).dropna(
                axis=1, how="all"
            )
            if len(close) <= horizon or close.shape[1] < count:
                return Book(())
            score = (1.0 - close.iloc[-1] / close.iloc[-1 - horizon]).dropna()
            if len(score) < count:
                return Book(())
            ordered = score.sort_values(ascending=False)
            score = {
                symbol: float(len(ordered) - index)
                for index, symbol in enumerate(ordered.index)
            }
            rank = {symbol: index for index, symbol in enumerate(universe)}
            ranked = sorted(
                score.items(), key=lambda item: (-abs(item[1]), rank.get(item[0], len(rank)))
            )
            chosen = [symbol for symbol, _ in ranked[:count]]
            gross = _target_gross(
                close[chosen], target=target, maximum_gross=maximum_gross
            )
            limits = dataclasses.replace(ctx.limits, gross=min(ctx.limits.gross, max(gross, 0.05)))
            returns = np.log(close[chosen]).diff()
            daily_vol = returns.tail(7 * 24).std() * np.sqrt(24.0)
            default_stop = float(np.clip(0.08, ctx.limits.min_stop, ctx.limits.max_stop))
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits).fillna(default_stop)
            return make_valid(
                score, universe, n=count, stops=stops, limits=limits, weighting="equal"
            )

    return InvertedMomentum()
'''
)

MAIN_CONFIGURATION = json.loads(
    (ROOT / "tournament/top40-v64/CONFIGURATION.json").read_text()
)
ROBUSTNESS_CONFIGURATIONS = (
    {"lookback_hours": 672, "momentum_hours": 336, "positions": 5, "stop_multiple": 3.0},
    {"lookback_hours": 672, "momentum_hours": 168, "positions": 4, "stop_multiple": 4.0},
    {"lookback_hours": 672, "momentum_hours": 168, "positions": 6, "stop_multiple": 2.0},
    {"lookback_hours": 672, "momentum_hours": 84, "positions": 5, "stop_multiple": 3.0},
)
COMPARATOR_TEMPLATES = {
    # A control differs from the main in its SOURCE only. The host runs every comparator with the
    # main's own configuration, so a participant cannot confound its own falsification test by
    # tuning sizing, position count or stops in one file and not the others. Shipping a partial
    # configuration here made the comparison match only by coincidence: two rounds were lost to
    # controls running 5 names and 3.0 stops against a main at 8 names and 6.0.
    "ablation": ("templates/compare_ablation.py", ABLATION_TEMPLATE),
    "simple": ("templates/compare_simple.py", SIMPLE_TEMPLATE),
    "negative": ("templates/compare_negative.py", NEGATIVE_TEMPLATE),
}


def _template_files(policy):
    """Build the template submission; comparator identities are computed from these exact bytes."""
    files = {
        "templates/strategy.py": STRATEGY_TEMPLATE,
        "templates/configuration.json": json.dumps(
            MAIN_CONFIGURATION, indent=2, sort_keys=True, allow_nan=False
        )
        + "\n",
    }
    for _, (path, content) in COMPARATOR_TEMPLATES.items():
        files[path] = content
    identities = {
        kind: {"source": hashlib.sha256(content.encode()).hexdigest()}
        for kind, (_, content) in COMPARATOR_TEMPLATES.items()
    }
    periods = [item["period"] for item in policy["authorized_periods"]]
    tests, comparators = [], {}
    for kind in policy["required_comparisons"]:
        for index, period in enumerate(periods):
            for cost in policy["cost_multipliers"]:
                identifier = f"{kind}_{index + 1}_cost{int(cost)}"
                tests.append(
                    {
                        "id": identifier,
                        "kind": kind,
                        "stage": "training",
                        "period": period,
                        "cost_multiplier": cost,
                        "risk_metric": "return_volatility",
                        "control": identities[kind],
                        "maximum_relative_risk_difference": policy[
                            "maximum_relative_risk_difference"
                        ],
                        "uncertainty": policy["uncertainty"],
                    }
                )
                path, _ = COMPARATOR_TEMPLATES[kind]
                comparators[identifier] = {"source": path}
    minimum_effect = max(policy["minimum_effects"]["mean_net_return"], 0.0001)
    registration = {
        "schema": "top40-v64-mechanism-v1",
        "mechanism": {
            "compensation": "Cross-sectional momentum compensation for directional trend exposure",
            "constraint": "Weekly long-only top-ranked perpetuals, equal weights, volatility stops",
            "observables": ["BTCUSDT", "ETHUSDT"],
            "costs": "5 bps fee plus 2.5 bps slippage per trade, doubled-cost scenario",
            "failure_regimes": ["sideways markets", "high volatility whipsaw", "flash crash"],
        },
        "components": [
            {
                "id": "momentum_forecast",
                "kind": "forecast",
                "essential": True,
                "claim": "Trailing cross-sectional momentum predicts positive next-week returns",
                # Name the control the host actually executes. The shipped kit measures the
                # ablation/simple/negative comparator templates; declaring a benchmark the
                # organizer never runs leaves the reviewer unable to verify the claim.
                "control": "comparators.risk_matched",
                "prediction": {
                    "metric": "mean_net_return",
                    "direction": "increase",
                    "minimum_effect": minimum_effect,
                    "outcome_horizon_hours": 24,
                    "minimum_information_lag_hours": 0,
                },
                "falsifier": "Momentum-ranked books do not beat risk-matched controls net of costs",
                "tests": tests,
            }
        ],
    }
    files["templates/registration.json"] = (
        json.dumps(registration, indent=2, sort_keys=True, allow_nan=False) + "\n"
    )
    # V64 wall law: scaffolding for the mandatory pre-registered self-test. Teams copy these
    # into /work/lane as SPLIT.json and SELF_TEST.json and fill in their declared windows and
    # claimed result; the organizer replays both windows with stress_lab.py --selftest.
    files["templates/split.json"] = (
        json.dumps(
            {
                "train_start": "2021-10-04T00:00:00Z",
                "train_end": "2023-01-02T00:00:00Z",
                "test_start": "2023-01-02T00:00:00Z",
                "test_end": "2023-06-26T00:00:00Z",
            },
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    )
    files["templates/self_test.json"] = (
        json.dumps(
            {
                "net_sharpe": 0.0,
                "train_sharpe": None,
                "test_start": "2023-01-02T00:00:00Z",
                "test_end": "2023-06-26T00:00:00Z",
                "method": "REPLACE: one line describing how this claim was produced",
            },
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    )
    files["templates/comparators.json"] = (
        json.dumps(comparators, indent=2, sort_keys=True, allow_nan=False) + "\n"
    )
    files["templates/robustness.json"] = (
        json.dumps(
            [
                # Point at the participant's own strategy, not the stock template. The host
                # requires every robustness variant to share the main source, so a default of
                # "templates/strategy.py" silently keeps referring to the unedited template
                # after the participant starts editing strategy.py, and every evaluate is then
                # refused for a source mismatch the error message does not explain.
                {"source": "strategy.py", "configuration": configuration}
                for configuration in ROBUSTNESS_CONFIGURATIONS
            ],
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    )
    return files


class _PublicSource(ast.NodeTransformer):
    def visit_Constant(self, node):
        if isinstance(node.value, str):
            node.value = node.value.replace("t9sdk.worker", "t62sdk.worker")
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


_OPEN_INTEREST_REFUSAL = (
    "raise ValueError('open interest is not available in this edition: the upstream source "
    "retains only 30 days of history, so no observation exists for any week of this calendar')"
)


class _OpenInterestRemoved(ast.NodeTransformer):
    """Replace every ``open_interest`` body with an explicit refusal.

    The two OI panels remain in the store ABI for compatibility, but Binance's
    ``openInterestHist`` retains only 30 days, so for a 2021-2026 calendar the panels are empty.
    A method that raises with the reason is honest; returning a frame of NaN invites a
    participant to build a signal on nothing.
    """

    def visit_FunctionDef(self, node):
        if node.name == "open_interest":
            node.body = [ast.parse(_OPEN_INTEREST_REFUSAL).body[0]]
        return node

    def visit_AsyncFunctionDef(self, node):
        if node.name == "open_interest":
            node.body = [ast.parse(_OPEN_INTEREST_REFUSAL).body[0]]
        return node


def _source(path, *, strip_open_interest=False):
    tree = _PublicSource().visit(ast.parse(path.read_text()))
    if strip_open_interest:
        tree = _OpenInterestRemoved().visit(tree)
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
            node.value = "top40-v64-mailbox-response-v1"
    return ast.unparse(_PublicSource().visit(module)) + "\n"


def _training_source():
    tree = ast.parse((ROOT / "src/crypto_trade/tournament/v9/eda.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == "T9_TRAINING_DATA":
            node.value = "T14_TRAINING_DATA"
    tree = _PublicSource().visit(tree)
    tree = _OpenInterestRemoved().visit(tree)
    ast.fix_missing_locations(tree)
    return ast.unparse(tree) + "\n"


def _write(root, name, content, files, mode=0o444):
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    target.chmod(mode)
    files[name] = hashlib.sha256(target.read_bytes()).hexdigest()


CHECK_LANE_SCRIPT = '''#!/usr/bin/env python3
"""Local preflight check for a participant lane before round end.

Verifies:
1. configuration.json is valid JSON, <= 5 tunable numeric/bool params, and matches --family.
2. strategy.py passes static AST rules (allowlisted imports, no tickers/dates/epochs/.open).
3. build_strategy(config) loads and produces valid Books on sample Mondays from the training mount.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

KIT_ROOT = Path(__file__).resolve().parent
if str(KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(KIT_ROOT))

from t14data import TrainingData
from t62sdk import Book, BookLimits, Member, validate_book

ALLOWED_IMPORTS = frozenset({
    "t62sdk", "numpy", "pandas", "scipy", "sklearn", "statsmodels", "lightgbm",
    "math", "statistics", "collections", "itertools", "functools", "dataclasses",
    "typing", "enum", "heapq", "bisect", "operator", "__future__", "abc",
    "numbers", "decimal", "fractions", "random",
})
FORBIDDEN_NAMES = frozenset({
    "open", "eval", "exec", "compile", "__import__", "globals", "locals",
    "vars", "setattr", "delattr", "breakpoint",
})
DATE_RE = re.compile(r"(?<!\\d)\\d{4}-\\d{2}-\\d{2}(?!\\d)")
SYMBOL_RE = re.compile(r"(?<![^\\W_])([^\\W_]+)[Uu][Ss][Dd][Tt](?![^\\W_])")
EPOCH_MS = re.compile(r"^1[5-9]\\d{11}$")
EPOCH_S = re.compile(r"^1[5-9]\\d{8}$")
VALID_FAMILIES = (
    "trend",
    "neutral_relative_value",
    "carry",
    "regime_gated_mean_reversion",
    "convex_vol_breakout",
)


def count_tunable(value) -> int:
    if isinstance(value, bool):
        return 1
    if isinstance(value, (int, float)):
        return 1
    if isinstance(value, str):
        # A string is the same hiding trick one type down: numeric degrees of freedom embedded in
        # "lookback=672,horizon=168,..." are counted, exactly as the grader's certification does.
        return len(re.findall(r"-?\\d+(?:\\.\\d+)?(?:[eE][-+]?\\d+)?", value))
    if isinstance(value, dict):
        return sum(count_tunable(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return sum(count_tunable(v) for v in value)
    return 0


def check_ast(source_text: str) -> list[str]:
    problems: list[str] = []
    try:
        tree = ast.parse(source_text)
    except SyntaxError as exc:
        return [f"syntax error: {exc}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_IMPORTS:
                    problems.append(f"line {node.lineno}: forbidden import {alias.name!r}")
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                root = node.module.split(".")[0]
                if root not in ALLOWED_IMPORTS:
                    problems.append(f"line {node.lineno}: forbidden import from {node.module!r}")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in FORBIDDEN_NAMES:
                problems.append(f"line {node.lineno}: forbidden builtin {node.id!r}")
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            if node.attr == "open":
                problems.append(f"line {node.lineno}: forbidden attribute .open (use df['open'])")
        elif isinstance(node, ast.Constant):
            val = node.value
            if isinstance(val, str):
                if DATE_RE.search(val):
                    problems.append(f"line {node.lineno}: date literal {val!r}")
                if SYMBOL_RE.search(val):
                    problems.append(f"line {node.lineno}: ticker literal {val!r}")
            elif isinstance(val, int) and not isinstance(val, bool):
                s = str(val)
                if EPOCH_MS.match(s) or EPOCH_S.match(s):
                    problems.append(f"line {node.lineno}: epoch integer {val}")
    return problems


class _MiniAccount:
    def __init__(self, equity=100000.0, high_water=100000.0, halted=False):
        self.equity = float(equity)
        self.high_water = float(high_water)
        self.cash = float(equity)
        self.positions = ()
        self.halted = bool(halted)
        self.drawdown = max(0.0, 1.0 - self.equity / self.high_water) if self.high_water > 0 else 0.0
        self.maximum_drawdown = self.drawdown


class _MiniCtx:
    def __init__(self, dt, universe, limits, close_map, funding_df, membership_df, prev, account=None):
        self.decision_time = dt
        self.universe = universe
        self.limits = limits
        self._bars = close_map
        self._funding = funding_df
        self._membership = membership_df
        self.previous_book = prev
        self.account = account if account is not None else _MiniAccount()

    def rng(self):
        return np.random.default_rng(14)

    def bars(self, field, *, hours, symbols=None):
        frame = self._bars[field]
        cols = list(symbols) if symbols is not None else [m.symbol for m in self.universe]
        idx = pd.date_range(self.decision_time - pd.Timedelta(hours=hours), periods=hours, freq="1h", tz="UTC")
        sub = frame.reindex(index=idx, columns=cols)
        return sub

    def funding(self, *, days, symbols=None):
        df = self._funding
        lo = self.decision_time - pd.Timedelta(days=days)
        mask = (df["funding_time"] >= lo) & (df["funding_time"] < self.decision_time)
        out = df.loc[mask]
        if symbols is not None:
            out = out[out["symbol"].isin(set(symbols))]
        return out.reset_index(drop=True)

    def benchmark(self, role, field, *, hours):
        sym = role + "USDT"
        frame = self._bars[field]
        idx = pd.date_range(self.decision_time - pd.Timedelta(hours=hours), periods=hours, freq="1h", tz="UTC")
        return frame[sym].reindex(idx)

    def membership_history(self, *, weeks):
        lo = self.decision_time - pd.Timedelta(weeks=weeks - 1)
        df = self._membership
        return df[(df["week"] >= lo) & (df["week"] <= self.decision_time)].reset_index(drop=True)

    def notices(self):
        return pd.DataFrame(columns=["notice_id", "symbol", "kind", "announced_at", "settlement_at"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", type=Path, default=Path("."), nargs="?")
    parser.add_argument("--family", default=None)
    parser.add_argument("--max-params", type=int, default=5)
    args = parser.parse_args()

    lane = args.lane.resolve()
    strategy_path = lane / "strategy.py"
    config_path = lane / "configuration.json"
    problems: list[str] = []

    if not strategy_path.is_file():
        problems.append("missing strategy.py")
    if not config_path.is_file():
        problems.append("missing configuration.json")
    if problems:
        for p in problems:
            print("FAIL:", p)
        return 1

    try:
        config = json.loads(config_path.read_text())
    except Exception as exc:
        print("FAIL: invalid configuration.json:", exc)
        return 1
    if not isinstance(config, dict):
        print("FAIL: configuration.json must be a JSON object")
        return 1

    # V64 wall law: a pre-registered self-test is REQUIRED, and it must sit strictly inside
    # the visible slice. The team declares its own generalization split (SPLIT.json), claims
    # the test-window result (SELF_TEST.json), and the organizer REPLAYS both windows with the
    # kit engine (stress_lab.py --selftest). Claim-vs-replay mismatch is a fabrication fail.
    rules_path = Path(__file__).resolve().parent / "docs" / "RULES.json"
    wall = start_visible = None
    try:
        _rules = json.loads(rules_path.read_text())
        _tr = _rules.get("training") or (_rules.get("calendar") or {}).get("training") or {}
        wall = str(_tr.get("end"))[:10] or None
        start_visible = str(_tr.get("start"))[:10] or None
    except Exception:
        pass
    split_p = lane / "SPLIT.json"
    claim_p = lane / "SELF_TEST.json"
    _split_end = None
    if not split_p.is_file():
        problems.append("missing SPLIT.json (pre-registered generalization split, V64 law)")
    else:
        try:
            _split = json.loads(split_p.read_text())
            _ts, _split_end = str(_split["test_start"])[:10], str(_split["test_end"])[:10]
            if _split_end <= _ts:
                problems.append("SPLIT.json test_end must follow test_start")
            if wall and _split_end > wall:
                problems.append("SPLIT.json test window crosses the published wall")
            if start_visible and _ts < start_visible:
                problems.append("SPLIT.json test window starts before the visible slice")
        except Exception as exc:
            problems.append(f"SPLIT.json unreadable: {exc}")
    if not claim_p.is_file():
        problems.append("missing SELF_TEST.json (claimed net_sharpe for the declared split; "
                        "the organizer replays it — verify with stress_lab.py --selftest)")
    else:
        try:
            _claim = json.loads(claim_p.read_text())
            _v = float(_claim["net_sharpe"])
            if not math.isfinite(_v) or abs(_v) > 20.0:
                problems.append("SELF_TEST.json net_sharpe is not a plausible number")
            _ce = str(_claim.get("test_end"))[:10]
            if _split_end and _ce and _ce != _split_end:
                problems.append("SELF_TEST.json test_end does not match SPLIT.json")
        except Exception as exc:
            problems.append(f"SELF_TEST.json unreadable: {exc}")

    n_params = count_tunable(config)
    if n_params > args.max_params:
        problems.append(f"tunable parameter count {n_params} exceeds cap {args.max_params}")

    fam = config.get("family")
    if fam not in VALID_FAMILIES:
        problems.append(f"configuration.json must declare a valid family in {VALID_FAMILIES}, got {fam!r}")
    elif args.family and fam != args.family:
        problems.append(f"configuration family {fam!r} does not match assigned family {args.family!r}")

    sleeve_flag = config.get("capital_preservation_sleeve", False)
    if not isinstance(sleeve_flag, bool):
        problems.append("capital_preservation_sleeve must be a boolean when declared")
    elif sleeve_flag:
        print("NOTE: capital_preservation_sleeve=true -> exempt from the P6 rally floor, but the book "
              "is INELIGIBLE for all-weather certification and paper promotion (V64 P6 sleeve rule).")

    source_text = strategy_path.read_text()
    problems.extend(check_ast(source_text))

    # Smoke test execution on sample Mondays from training mount
    if not problems:
        try:
            ns: dict = {}
            exec(compile(source_text, str(strategy_path), "exec"), ns)
            if "build_strategy" not in ns:
                problems.append("strategy.py does not define build_strategy(configuration)")
            else:
                strat = ns["build_strategy"](config)
                td = TrainingData()
                rules = json.loads((KIT_ROOT / "docs/RULES.json").read_text())
                limits = BookLimits(**rules["execution"]["book_limits"])
                bars = {f: td.panel(f) for f in ("open", "high", "low", "close", "volume", "quote_volume", "trades", "taker_buy_volume", "taker_buy_quote_volume")}
                funding_df = td.funding()
                funding_df["funding_time"] = pd.to_datetime(funding_df["funding_time"], utc=True)
                memb = td.membership()
                memb["week"] = pd.to_datetime(memb["week"], utc=True)
                weeks = sorted(memb["week"].unique())
                sample_weeks = sorted({
                    weeks[len(weeks) // 2],
                    weeks[max(0, len(weeks) - 20)],
                    weeks[max(0, len(weeks) - 10)],
                    weeks[max(0, len(weeks) - 2)],
                })
                prev = None
                non_empty = 0
                for wk in sample_weeks:
                    rows = memb[memb["week"] == wk].sort_values("rank")
                    universe = tuple(Member(str(r.symbol), int(r.rank), float(r.median_quote_volume)) for r in rows.itertuples())
                    ctx = _MiniCtx(pd.Timestamp(wk), universe, limits, bars, funding_df, memb, prev)
                    book = strat.decide(ctx)
                    if not isinstance(book, Book):
                        problems.append(f"decide() at {wk} returned {type(book).__name__}, expected Book")
                        break
                    validate_book(book, [m.symbol for m in universe], limits)
                    prev = book
                    if book.positions:
                        non_empty += 1
                        ws = np.array([p.weight for p in book.positions], dtype=float)
                        gross = float(np.abs(ws).sum())
                        net = float(ws.sum())
                        if gross > 0:
                            shares = np.abs(ws) / gross
                            breadth = float(1.0 / np.sum(shares ** 2))
                            max_share = float(np.max(shares))
                            net_ratio = abs(net) / gross
                            if breadth < 12.0 - 1e-6:
                                problems.append(f"sample week {str(wk)[:10]}: effective breadth {breadth:.2f} < 12")
                            if max_share > 0.25 + 1e-6:
                                problems.append(f"sample week {str(wk)[:10]}: max symbol share {max_share:.3f} > 0.25")
                            if net_ratio > 0.50 + 1e-6:
                                problems.append(f"sample week {str(wk)[:10]}: |net|/gross {net_ratio:.3f} > 0.50")
                        if abs(net) > 0.45 + 1e-6:
                            problems.append(f"sample week {str(wk)[:10]}: |net| {abs(net):.3f} > 0.45")
                if not problems and non_empty == 0:
                    problems.append("strategy returned empty Book on all 4 sample Mondays")

                # Fast 2-shock local stress canary: (1) 8h missing/NaN bars, (2) -12% gap under 6% DD
                if not problems:
                    wk_s = sample_weeks[-1]
                    rows_s = memb[memb["week"] == wk_s].sort_values("rank")
                    uni_s = tuple(Member(str(r.symbol), int(r.rank), float(r.median_quote_volume)) for r in rows_s.itertuples())
                    top3 = [m.symbol for m in uni_s[:3]]
                    # Canary 1: 8h missing bars
                    bars_nan = {k: v.copy() for k, v in bars.items()}
                    mask_8h = (bars_nan["close"].index >= pd.Timestamp(wk_s) - pd.Timedelta(hours=8)) & (bars_nan["close"].index < pd.Timestamp(wk_s))
                    for f in ("open", "high", "low", "close", "volume", "quote_volume"):
                        for sym in top3:
                            if sym in bars_nan[f].columns:
                                bars_nan[f].loc[mask_8h, sym] = np.nan
                    book_nan = strat.decide(_MiniCtx(pd.Timestamp(wk_s), uni_s, limits, bars_nan, funding_df, memb, prev))
                    if not isinstance(book_nan, Book):
                        problems.append("stress canary (8h missing bars): did not return Book")
                    else:
                        validate_book(book_nan, [m.symbol for m in uni_s], limits)

                    # Canary 2: -12% gap + 6% trailing drawdown
                    bars_gap = {k: v.copy() for k, v in bars.items()}
                    mask_1h = (bars_gap["close"].index >= pd.Timestamp(wk_s) - pd.Timedelta(hours=4)) & (bars_gap["close"].index < pd.Timestamp(wk_s))
                    for f in ("open", "high", "low", "close"):
                        for sym in top3:
                            if sym in bars_gap[f].columns:
                                bars_gap[f].loc[mask_1h, sym] = bars_gap[f].loc[mask_1h, sym] * 0.88
                    dd_acct = _MiniAccount(equity=94000.0, high_water=100000.0)
                    book_gap = strat.decide(_MiniCtx(pd.Timestamp(wk_s), uni_s, limits, bars_gap, funding_df, memb, prev, account=dd_acct))
                    if not isinstance(book_gap, Book):
                        problems.append("stress canary (-12% gap + 6% DD): did not return Book")
                    else:
                        validate_book(book_gap, [m.symbol for m in uni_s], limits)
        except Exception as exc:
            problems.append(f"execution smoke test failed: {type(exc).__name__}: {exc}")

    if problems:
        print(f"PREFLIGHT FAILED ({len(problems)} issue(s)):")
        for p in problems:
            print("  -", p)
        return 1
    print(f"PREFLIGHT PASSED: family={fam}, tunable_params={n_params}/{args.max_params}, AST clean, sample Books valid.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def export_kit(destination, *, design, python=None, synthetic=False):
    require_runtime()
    design = validate_design(design, require_frozen=not synthetic)
    destination = private_root(destination, synthetic=synthetic)
    if destination.resolve() != destination or destination.exists():
        raise ValueError("kit export requires a fresh real destination")
    if python is not None and Path(python) != ROOT / ".venv/bin/python":
        raise ValueError("kit construction uses this worktree's V64 Python only")
    if not synthetic and design["state"] != "frozen":
        raise ValueError("freeze V64 rules before participant export")
    destination.mkdir(parents=True, mode=0o700)
    files = {}
    sdk_source = ROOT / "src/crypto_trade/tournament/v9/sdk"
    for name in SDK_FILES:
        content = _source(sdk_source / name, strip_open_interest=name == "api.py")
        if name == "__init__.py":
            content = content.rstrip() + (
                "\nfrom .risk_v64 import (\n"
                "    crash_de_risk_scale,\n"
                "    drawdown_risk_scale,\n"
                "    dual_window_vol,\n"
                "    enforce_exposure_limits,\n"
                "    factor_health_scale,\n"
                ")\n"
            )
        _write(destination, "t62sdk/" + name, content, files)
    _write(
        destination,
        "t62sdk/risk_v64.py",
        _source(Path(__file__).with_name("sdk_risk_v64.py")),
        files,
    )
    round_seconds = design["research_budget"]["active_seconds_per_round"]
    _write(destination, "t62sdk/transport.py", _transport_source(round_seconds), files)
    _write(destination, "t62sdk/client.py", _source(Path(__file__).with_name("client.py")), files)
    _write(destination, "t14data.py", _training_source(), files)
    _write(destination, "check_lane.py", CHECK_LANE_SCRIPT, files, mode=0o555)
    _write(
        destination,
        "stress_lab.py",
        Path(__file__).with_name("stress_lab.py").read_text(),
        files,
        mode=0o555,
    )
    _write(
        destination,
        "docs/GENERALIZATION.md",
        (ROOT / "tournament/top40-v64/PARTICIPANT-RULES.md").read_text(),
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
        (ROOT / "tournament/top40-v64/PARTICIPANT-WORKFLOW.md").read_text(),
        files,
    )
    # Template submission files -- teams copy and modify these to produce a submission.
    for name, content in _template_files(design["evidence_policy"]).items():
        _write(destination, name, content, files)
    _write(
        destination,
        "docs/API.md",
        (ROOT / "tournament/top40-v64/PARTICIPANT-API.md").read_text(),
        files,
    )
    launcher = (
        "#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
        "sys.path.insert(0,str(Path(__file__).resolve().parent))\n"
        "from t62sdk.client import main\nraise SystemExit(main())\n"
    )
    _write(destination, "t14", launcher, files, mode=0o555)
    _write(
        destination, "bin/t14", launcher.replace(".parent))", ".parents[1]))"), files, mode=0o555
    )
    manifest = dict(
        schema="top40-v64-participant-kit-v1",
        edition="top40-v64",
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
        manifest["schema"] != "top40-v64-participant-kit-v1"
        or manifest["edition"] != "top40-v64"
        or digest(manifest) != identity
    ):
        raise ValueError("V64 participant kit manifest changed")
    if design is not None and manifest["design"] != digest(validate_design(design)):
        raise ValueError("participant kit differs from the frozen V64 rules")
    round_seconds = (
        design["research_budget"]["active_seconds_per_round"]
        if design is not None
        else json.loads((root / "docs/RULES.json").read_text())["research_budget"][
            "active_seconds_per_round"
        ]
    )
    policy = (
        design["evidence_policy"]
        if design is not None
        else json.loads((root / "docs/RULES.json").read_text())["evidence_policy"]
    )
    if design is not None and policy is None:
        raise ValueError("freeze the complete evidence policy before a participant export")
    if manifest.get("transport") != _transport_contract(round_seconds):
        raise ValueError("V64 transport wait differs from the frozen active-round budget")
    public_files = {"t62sdk/" + name for name in SDK_FILES} | {
        "t62sdk/risk_v64.py",
        "t62sdk/transport.py",
        "t62sdk/client.py",
        "t14data.py",
        "check_lane.py",
        "stress_lab.py",
        "t14",
        "bin/t14",
        "docs/GENERALIZATION.md",
        "docs/API.md",
        "docs/RULES.json",
        "docs/REGISTRATION.json",
        "docs/WORKFLOW.md",
    } | set(_template_files(policy).keys())
    if set(manifest["files"]) != public_files:
        raise ValueError("participant kit escaped the reviewed public file allowlist")
    reviewed = {}
    for name in SDK_FILES:
        content = _source(
            ROOT / "src/crypto_trade/tournament/v9/sdk" / name,
            strip_open_interest=name == "api.py",
        )
        if name == "__init__.py":
            content = content.rstrip() + (
                "\nfrom .risk_v64 import (\n"
                "    crash_de_risk_scale,\n"
                "    drawdown_risk_scale,\n"
                "    dual_window_vol,\n"
                "    enforce_exposure_limits,\n"
                "    factor_health_scale,\n"
                ")\n"
            )
        reviewed["t62sdk/" + name] = content
    reviewed.update(
        {
            "t62sdk/risk_v64.py": _source(Path(__file__).with_name("sdk_risk_v64.py")),
            "t62sdk/transport.py": _transport_source(round_seconds),
            "t62sdk/client.py": _source(Path(__file__).with_name("client.py")),
            "t14data.py": _training_source(),
            "check_lane.py": CHECK_LANE_SCRIPT,
            "stress_lab.py": Path(__file__).with_name("stress_lab.py").read_text(),
            "docs/GENERALIZATION.md": (
                ROOT / "tournament/top40-v64/PARTICIPANT-RULES.md"
            ).read_text(),
            "docs/REGISTRATION.json": json.dumps(registration_schema(), indent=2, allow_nan=False)
            + "\n",
        }
    )
    for name, content in _template_files(policy).items():
        reviewed[name] = content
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