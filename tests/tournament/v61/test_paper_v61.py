"""Unit tests for V62 equal-weight ensemble builder, paper desk tooling, and live paper risk watchdog."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _load_tool(name: str):
    path = ROOT / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"test_tool_{name}", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_normalize_desk_name_supports_teams_and_ensembles():
    paper_v62 = _load_tool("paper_v62")
    assert paper_v62.normalize_desk_name("3") == "team-03"
    assert paper_v62.normalize_desk_name("05") == "team-05"
    assert paper_v62.normalize_desk_name("team-06") == "team-06"
    assert paper_v62.normalize_desk_name("ensemble-stage2") == "ensemble-stage2"


def test_qualified_desk_bundle_resolves_exact_catchup_bundle(tmp_path):
    paper_v62 = _load_tool("paper_v62")
    rel = tmp_path / "release"
    bundle_id = "abc123def456"
    rep_dir = rel / "catchup" / "team-05" / "report"
    b_dir = rep_dir / "bundles" / bundle_id
    b_dir.mkdir(parents=True)
    (b_dir / "strategy.py").write_text("def build_strategy(cfg):\n    return None\n")
    (rep_dir / "bundles" / f"{bundle_id}.json").write_text(
        json.dumps({"configuration": {"family": "convex_vol_breakout", "vol_target": 0.065}})
    )
    (rep_dir / "report.json").write_text(json.dumps({"bundle": bundle_id, "identity": "rep-id-1"}))
    (rel / "catchup" / "field.json").write_text(
        json.dumps([{"team": "team-05", "round": 2, "family": "convex_vol_breakout"}])
    )

    src, cfg, rep_p, bound, rnd, fam = paper_v62.qualified_desk_bundle(rel, "team-05")
    assert src == b_dir / "strategy.py"
    assert cfg["vol_target"] == 0.065
    assert rep_p == rep_dir / "report.json"
    assert bound["identity"] == "rep-id-1"
    assert rnd == "r2"
    assert fam == "convex_vol_breakout"


def test_paper_watchdog_detects_drawdown_tail_parity_and_cost_drift():
    paper_v62 = _load_tool("paper_v62")
    clean = paper_v62.evaluate_watchdog(
        dict(hours=100, net_return=0.01, max_hourly_drawdown=0.02, worst_day_return=-0.01, halted=False, ruined=False),
        parity_result=dict(passed=True),
        forward_2x=dict(hours=100, net_return=0.008),
    )
    assert clean["ok"] and clean["alerts"] == []

    bad = paper_v62.evaluate_watchdog(
        dict(hours=100, net_return=-0.05, max_hourly_drawdown=0.095, worst_day_return=-0.035, halted=True, ruined=False),
        parity_result=dict(passed=False),
        forward_2x=dict(hours=100, net_return=-0.07),
    )
    assert not bad["ok"]
    assert "PARITY_FAIL" in bad["alerts"]
    assert "ACCOUNT_HALT" in bad["alerts"]
    assert any(a.startswith("FWD_DD>") for a in bad["alerts"])
    assert any(a.startswith("WORST_DAY<") for a in bad["alerts"])
    assert any(a.startswith("COST_DRIFT>") for a in bad["alerts"])


def test_ensemble_builder_emits_isolated_strategy_with_dd_throttle(tmp_path, monkeypatch):
    from crypto_trade.tournament.v62 import design as D, export as E

    monkeypatch.setattr(E, "require_runtime", lambda: None)
    kit_dir = tmp_path / "kit-v62"
    d = json.loads((ROOT / "tournament/top40-v62/design.json").read_text())
    E.export_kit(kit_dir, design=D.validate_design(d, require_frozen=False), synthetic=True)
    assert E.verify_kit(kit_dir, design=d)

    builder = _load_tool("build_v62_ensemble")
    leg_a = (
        "from __future__ import annotations\n"
        "from t62sdk import Book, Position\n"
        "def build_strategy(cfg):\n"
        "    class S:\n"
        "        def decide(self, ctx):\n"
        "            return Book((\n"
        "                Position('BTCUSDT', 0.14, 0.10),\n"
        "                Position('BNBUSDT', 0.14, 0.10),\n"
        "                Position('ETHUSDT', -0.14, 0.10),\n"
        "                Position('XRPUSDT', -0.14, 0.10),\n"
        "            ))\n"
        "    return S()\n"
    )
    leg_b = (
        "from __future__ import annotations\n"
        "from t62sdk import Book, Position\n"
        "def build_strategy(cfg):\n"
        "    class S:\n"
        "        def decide(self, ctx):\n"
        "            return Book((\n"
        "                Position('BTCUSDT', 0.12, 0.16),\n"
        "                Position('ADAUSDT', 0.12, 0.12),\n"
        "                Position('SOLUSDT', -0.12, 0.12),\n"
        "                Position('DOGEUSDT', -0.12, 0.12),\n"
        "            ))\n"
        "    return S()\n"
    )
    source = builder.render_ensemble_source(
        [
            dict(
                team="team-01", round="r1", family="trend", weight=0.5,
                source_text=leg_a, source_sha256="a" * 64,
                configuration={"family": "trend"}, config_sha256="1" * 64,
            ),
            dict(
                team="team-02", round="r1", family="neutral_relative_value", weight=0.5,
                source_text=leg_b, source_sha256="b" * 64,
                configuration={"family": "neutral_relative_value"}, config_sha256="2" * 64,
            ),
        ],
        name="ensemble-stage2",
        release_identity="rel-test",
    )

    if str(kit_dir) not in sys.path:
        sys.path.insert(0, str(kit_dir))
    from t62sdk import BookLimits

    ns = {}
    exec(compile(source, "<ensemble-v62-test>", "exec"), ns)
    strat = ns["build_strategy"](
        {"max_abs_net": 0.45, "max_net_ratio": 0.45, "portfolio_dd_throttle": {"soft_dd": 0.04, "hard_dd": 0.08, "min_scale": 0.25}}
    )
    limits = BookLimits(min_stop=0.03, max_stop=0.18)

    class MockCtx:
        def __init__(self, equity):
            self.account = type("Acc", (), {"halted": False, "equity": equity, "high_water": 100000.0})()
            self.previous_book = None
            self.limits = limits

    book_full = strat.decide(MockCtx(100000.0))
    book_throttled = strat.decide(MockCtx(92000.0))  # 8% DD -> min_scale = 0.25
    gross_full = sum(abs(p.weight) for p in book_full.positions)
    gross_throttled = sum(abs(p.weight) for p in book_throttled.positions)
    assert gross_full > 0.35
    assert abs(gross_throttled / gross_full - 0.25) < 0.02
    assert all(0.03 <= p.stop <= 0.18 for p in book_full.positions)
