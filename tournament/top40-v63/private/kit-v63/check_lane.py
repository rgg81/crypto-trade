#!/usr/bin/env python3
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
DATE_RE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
SYMBOL_RE = re.compile(r"(?<![^\W_])([^\W_]+)[Uu][Ss][Dd][Tt](?![^\W_])")
EPOCH_MS = re.compile(r"^1[5-9]\d{11}$")
EPOCH_S = re.compile(r"^1[5-9]\d{8}$")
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
        return len(re.findall(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", value))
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

    # V63 wall law: a pre-registered self-test is REQUIRED, and it must sit strictly inside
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
        problems.append("missing SPLIT.json (pre-registered generalization split, V63 law)")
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
              "is INELIGIBLE for all-weather certification and paper promotion (V63 P6 sleeve rule).")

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
