"""Template-level checks on the shipped kit.

These assert the *meaning* of a shipped default rather than a number, so a future edit that
reintroduces the unit error fails here instead of in a live round.
"""

import ast
import importlib.util
import math
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v14.export import export_kit
from crypto_trade.tournament.v14.runtime import ROOT
from crypto_trade.tournament.v14.synthetic import fixture_design

HOURLY_SIGMA = 0.001


def _kit(tmp_path):
    design = fixture_design("a" * 64)
    root = tmp_path / "kit"
    export_kit(root, design=design, synthetic=True)
    return root


def _strategy_module(root):
    spec = importlib.util.spec_from_file_location(
        "kit_strategy_template", root / "templates" / "strategy.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(root))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(root))
    return module


def _context(symbols, rows=400):
    """Alternate every hour so the hourly log-return sigma is known exactly."""
    index = pd.date_range("2022-07-11", periods=rows, freq="1h", tz="UTC")
    steps = np.where(np.arange(rows) % 2 == 0, HOURLY_SIGMA, -HOURLY_SIGMA)
    # drift up slightly so momentum exists and the strategy does not return an empty book
    path = np.cumsum(steps) + np.arange(rows) * 1e-5
    close = pd.DataFrame(
        {symbol: 100.0 * np.exp(path) for symbol in symbols}, index=index
    )
    members = [
        SimpleNamespace(symbol=symbol, rank=index + 1, median_quote_volume=1e9)
        for index, symbol in enumerate(symbols)
    ]
    return SimpleNamespace(
        universe=members,
        bars=lambda field, hours=None, symbols=None: close.loc[:, symbols].tail(hours),
    )


def test_template_stop_is_the_declared_multiple_of_a_weekly_sigma(tmp_path):
    """stop_multiple k must produce a stop k weekly sigmas wide, not k hours wide."""
    root = _kit(tmp_path)
    module = _strategy_module(root)
    multiple = 3.0
    strategy = module.build_strategy(
        {
            "lookback_hours": 200,
            "momentum_hours": 120,
            "positions": 2,
            "stop_multiple": multiple,
        }
    )
    book = strategy.decide(_context(["AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT"]))
    assert book.positions, "template returned an empty book on a rising synthetic panel"

    daily_sigma = HOURLY_SIGMA * math.sqrt(24.0)
    weekly_sigma = daily_sigma * math.sqrt(7.0)
    expected = min(max(multiple * weekly_sigma, 0.02), 0.30)
    for position in book.positions:
        # rel=1e-2 absorbs the ddof=1 factor of the trailing standard deviation
        assert position.stop == pytest.approx(expected, rel=1e-2)


def test_open_interest_is_refused_rather_than_served_empty(tmp_path):
    """OI cannot be sourced historically, so the accessors must refuse and the docs must say so."""
    root = _kit(tmp_path)
    api_doc = (root / "docs" / "API.md").read_text()
    assert "Open-interest panels use explicit availability timestamps" not in api_doc
    assert "NOT available" in api_doc

    for path in (root / "t14sdk" / "api.py", root / "t14data.py"):
        tree = ast.parse(path.read_text())
        found = False
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                node.name == "open_interest"
            ):
                found = True
                assert len(node.body) == 1, f"{path.name} open_interest still does work"
                assert isinstance(node.body[0], ast.Raise), f"{path.name} does not refuse"
                assert "open interest is not available" in ast.unparse(node.body[0])
        assert found, f"{path.name} has no open_interest method"


def test_comparator_templates_match_the_main_stop_policy(tmp_path):
    """A control must differ only in its signal, not in how its stops are sized.

    Every comparator used to hard-code stops=0.06 while the main sized its stop from realised
    volatility, so the published comparison measured the stop policy as well as the signal. The
    independent review caught it as "control execution is not matched to main".
    """
    root = _kit(tmp_path)
    for name in ("compare_ablation.py", "compare_simple.py", "compare_negative.py"):
        source = (root / "templates" / name).read_text()
        assert "stops=0.06" not in source, f"{name} hard-codes the stop instead of sizing it"
        assert "stop_from_vol" in source, f"{name} does not size its stop from volatility"
        assert 'stop_multiple = float(configuration.get("stop_multiple", 3.0))' in source, (
            f"{name} ignores its own configuration's stop multiple, so a team that tunes stops "
            "cannot build an execution-matched control"
        )
        assert "stop_from_vol(daily_vol, stop_multiple" in source


def test_kit_exports_rank_by_value_to_defuse_the_absolute_ranking_trap(tmp_path):
    """make_valid ranks by |score| and signs each weight like the score.

    A raw momentum return therefore longs the biggest winners and SHORTS the biggest losers. An
    independent reviewer read that as "the main does not implement a clean positive
    cross-sectional momentum book". rank_by_value ranks by value instead, so the correct pattern
    is discoverable from the shipped kit rather than something each participant must reinvent.
    """
    root = _kit(tmp_path)
    helpers = (root / "t14sdk" / "helpers.py").read_text()
    assert "def rank_by_value(" in helpers
    assert "rank_by_value" in (root / "t14sdk" / "__init__.py").read_text()
    api = (root / "docs" / "API.md").read_text()
    assert "rank_by_value" in api, "the ranking trap must be documented where participants read"
    assert "make_valid" in api


def test_every_sdk_export_is_permitted_by_the_structural_review():
    """The SDK surface and the source guard must not drift apart.

    rank_by_value was added to the kit while the guard's permitted-name list still rejected it,
    so every participant who used the new helper had its source refused as a forbidden import.
    That cost ten blind attempts in one round. Any future export is caught here instead.
    """
    import crypto_trade.tournament.v9.sdk as sdk
    from crypto_trade.tournament.v9.source_review import T7SDK_EXPORTS

    missing = sorted(set(sdk.__all__) - T7SDK_EXPORTS)
    assert not missing, f"exported by the SDK but refused by the source guard: {missing}"


def test_kit_carries_no_organizer_material_or_bytecode(tmp_path):
    """Running anything inside the kit writes __pycache__, whose bytecode embeds host paths."""
    root = _kit(tmp_path)
    offenders = [
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.suffix in {".pyc", ".pyo"} or path.name in {"__pycache__", ".git"}
    ]
    assert offenders == []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_bytes().decode("utf-8", errors="ignore")
        assert "/home/" not in text, f"{path.relative_to(root)} names an absolute organizer path"
        assert "crypto_trade" not in text, f"{path.relative_to(root)} names the organizer package"


def test_training_summary_reports_the_volatility_regime(tmp_path):
    """Participants need the vol distribution; a 0.50 ceiling is invisible without it."""
    root = _kit(tmp_path)
    source = (root / "t14data.py").read_text()
    tree = ast.parse(source)
    methods = {
        node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
    }
    assert "summary" in methods
    assert "annualized_volatility" in source
    assert "p10" in source and "median" in source and "p90" in source
    assert "summary()" in (root / "docs" / "API.md").read_text()


def test_open_interest_refusal_stays_out_of_the_shared_sources():
    """The shared v9 sources still serve older editions; only the V14 export may refuse."""
    source = (ROOT / "src/crypto_trade/tournament/v9/eda.py").read_text()
    assert "def open_interest" in source
    assert "open interest is not available" not in source


def test_template_stop_is_not_the_hourly_unit_error(tmp_path):
    """Guard the specific defect: sizing a 7-day stop with sqrt(7) HOURS."""
    root = _kit(tmp_path)
    module = _strategy_module(root)
    multiple = 3.0
    strategy = module.build_strategy(
        {
            "lookback_hours": 200,
            "momentum_hours": 120,
            "positions": 2,
            "stop_multiple": multiple,
        }
    )
    book = strategy.decide(_context(["AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT"]))
    hours_only = HOURLY_SIGMA * multiple * math.sqrt(7.0)
    days_wide = hours_only * math.sqrt(24.0)
    for position in book.positions:
        assert position.stop == pytest.approx(min(max(days_wide, 0.02), 0.30), rel=1e-2)
        assert position.stop != pytest.approx(min(max(hours_only, 0.02), 0.30), rel=1e-6)
        # the two interpretations differ by sqrt(24) before the clamp
        assert position.stop / hours_only == pytest.approx(math.sqrt(24.0), rel=1e-2)
