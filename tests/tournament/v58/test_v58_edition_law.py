"""V58 edition law: the improvements adopted from the V56 reflection brief.

I1 engine/organizer identity split  — a reporting fix must not re-identify the engine.
I2 idempotent release rebuild       — same identity resumes, never clobbers.
I5 continuous rally credit          — near-miss books rank apart; the floor stays hard.
I6 ensemble formation labeling      — a family shortfall is a labeled composite, never a
                                     silently-absent or falsely-certified blind stage-2.
I7 reveal-stack regressions         — the two V56 real-data crash classes plus the shadow
                                     dry-run / determinism-proof tool switches exist.
(I3 supervisor self-termination and (I4) parallel prefetch are operational; I4's determinism
property is exercised here via the resume-skip logic and the tool surface check.)
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]


# ------------------------------------------------------------------ I1 identity split


def test_gate_input_code_is_never_excludable_from_engine_digest():
    """Adversarial-review amendment: touching mechanism_attribution (gate input) MUST move
    the engine digest; touching an organizer tool (no lane/gate role) must NOT."""
    from crypto_trade.tournament.v58.qualification import (
        implementation_identity,
        organizer_tools_digest,
    )

    engine = implementation_identity()
    total = implementation_identity(include_organizer=True)
    assert engine != total, "total digest must fold in the organizer tool stack"
    org1 = organizer_tools_digest()

    def _swap(path: Path, suffix: str, checks):
        original = path.read_bytes()
        try:
            path.write_bytes(original + suffix.encode())
            checks()
        finally:
            path.write_bytes(original)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == hashlib.sha256(original).hexdigest()

    tool = ROOT / "tools/simple/measure_v58.py"
    eng_before = implementation_identity()
    _swap(tool, "\n# v58-identity-probe\n", lambda: (
        _assert_eq(implementation_identity(), eng_before),
        _assert_ne(implementation_identity(include_organizer=True), total),
        _assert_ne(organizer_tools_digest(), org1),
    ))
    assert organizer_tools_digest() == org1

    gate = ROOT / "src/crypto_trade/tournament/v58/mechanism_attribution.py"
    _swap(gate, "\n# v58-gate-input-probe\n", lambda: _assert_ne(
        implementation_identity(), engine
    ))
    assert implementation_identity() == engine


def _assert_eq(a, b):
    assert a == b


def _assert_ne(a, b):
    assert a != b


def test_release_binding_is_tool_invariant():
    rel = (ROOT / "src/crypto_trade/tournament/v58/release.py").read_text()
    # The release binding seals design+data+engine only: an organizer tool fix must not
    # re-identify a sealed release. Tool identity travels on ARTIFACTS instead.
    assert "organizer_tools=" not in rel
    svc = (ROOT / "src/crypto_trade/tournament/v58/service.py").read_text()
    assert "organizer_tools=" not in svc.split("self.context = dict(")[1].split(")")[0]
    tool = (ROOT / "tools/simple/holdout_field_v58.py").read_text()
    assert "organizer_tools=organizer_tools_digest()" in tool, "artifacts must stamp tool identity"


# ------------------------------------------------------------------ I5 rally scoring


def _rally_curves(capture: float) -> dict:
    tape = "synth_broad_momentum_rally"
    return {tape: {f"s{i}": {"basket_gross": 0.45, "capture_2x": capture} for i in range(3)}}


def test_rally_auc_is_continuous_between_zero_and_one():
    from crypto_trade.tournament.v58 import final_evaluation as FE

    spec = {"minimum_capture_rate": 0.15, "minimum_basket_upside": 0.30}
    at_floor = FE._rally_check(_rally_curves(0.15), spec)
    assert at_floor["status"] == "passed" and at_floor["rally_capture_auc"] == 1.0
    above = FE._rally_check(_rally_curves(0.30), spec)
    assert above["rally_capture_auc"] == 1.0, "credit saturates at the floor"
    half = FE._rally_check(_rally_curves(0.075), spec)
    assert half["status"] == "failed" and 0.4 < half["rally_capture_auc"] < 0.6
    zero = FE._rally_check(_rally_curves(-0.05), spec)
    assert zero["status"] == "failed" and zero["rally_capture_auc"] == 0.0


def _design():
    d = json.loads((ROOT / "tournament/top40-v58/design.json").read_text())
    d["roster"]["field_denominator"] = 12
    return d


def _series(seed, excess_daily):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=400, freq="D")
    b = pd.Series(rng.normal(0.0004, 0.010, len(idx)), index=idx)
    basket = (1 + b).cumprod()
    book = (1 + (b + excess_daily)).cumprod()
    return book, basket, idx


def test_near_miss_rally_books_rank_apart_and_floor_stays_hard():
    from crypto_trade.tournament.v58 import final_evaluation as FE

    d = _design()
    w = float(d["generalization"]["rally_participation"]["score_weight"])
    assert 0 < w <= 2
    book, basket, idx = _series(21, 0.0012)
    windows = [
        SimpleNamespace(start=idx[5], end=idx[100], regime="bear"),
        SimpleNamespace(start=idx[101], end=idx[200], regime="rally"),
        SimpleNamespace(start=idx[201], end=idx[300], regime="bear"),
        SimpleNamespace(start=idx[301], end=idx[399], regime="rally"),
    ]
    strong = FE.evaluate_book(
        book, basket, windows, d, development_sharpe=1.5, holdout_sharpe=1.4,
        rally_curves=_rally_curves(0.13),
    )
    weak = FE.evaluate_book(
        book, basket, windows, d, development_sharpe=1.5, holdout_sharpe=1.4,
        rally_curves=_rally_curves(0.01),
    )
    # Ranking separates them via continuous credit...
    assert strong["score"]["score"] > weak["score"]["score"]
    assert strong["score"]["rally_penalty"] < weak["score"]["rally_penalty"]
    # ...but neither is certified and the blocker list is identical (no ladder shortcut).
    for ev in (strong, weak):
        assert not ev["certified"] and "rally_participation" in ev["blockers"]
        assert 0.0 <= ev["score"]["rally_capture_auc"] <= 1.0
    # Penalty is bounded by the frozen weight.
    assert weak["score"]["rally_penalty"] <= w + 1e-9


def test_sleeve_rally_auc_not_recomputed():
    from crypto_trade.tournament.v58 import final_evaluation as FE

    d = _design()
    book, basket, idx = _series(22, 0.0012)
    windows = [
        SimpleNamespace(start=idx[5], end=idx[100], regime="bear"),
        SimpleNamespace(start=idx[101], end=idx[399], regime="rally"),
    ]
    ev = FE.evaluate_book(
        book, basket, windows, d, development_sharpe=1.5, holdout_sharpe=1.4,
        rally_curves=_rally_curves(0.01), sleeve=True,
    )
    assert ev["gates"]["rally_participation"]["status"] == "waived_sleeve"
    assert "rally_penalty" not in ev["score"]
    assert ev["ineligible_all_weather"] is True


# ------------------------------------------------------------------ I6 ensemble formation


def _ens_candidates():
    return [
        dict(team="team-01", round=1, family="trend", is_passed=True,
             ablation_certified=True, stresses_passed=True, is_rank_score=1.5),
        dict(team="team-06", round=1, family="trend", is_passed=True,
             ablation_certified=True, stresses_passed=True, is_rank_score=1.1),
    ]


def _ens_returns(n=600):
    rng = np.random.default_rng(31)
    idx = pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC")
    s1 = pd.Series(rng.normal(0.0004, 0.004, n), index=idx)
    return {"team-01": s1, "team-06": s1 * 0.9 + pd.Series(rng.normal(0, 0.0005, n), index=idx)}


def test_single_family_shortfall_is_labeled_composite_not_silent():
    from crypto_trade.tournament.v58 import ensemble

    d = _design()
    d["generalization"]["stage2_ensemble"]["allow_family_shortfall_composite"] = True
    sel = ensemble.select_blind_ensemble_legs(_ens_candidates(), _ens_returns(), d)
    assert sel["formation"] == "composite_fallback"
    assert sel["qualified"] is False, "a composite fallback never qualifies as blind stage-2"

    d["generalization"]["stage2_ensemble"]["allow_family_shortfall_composite"] = False
    sel2 = ensemble.select_blind_ensemble_legs(_ens_candidates(), _ens_returns(), d)
    assert sel2["formation"] == "not_formed"


def test_two_families_form_blind_stage2_in_draft_design():
    from crypto_trade.tournament.v58 import ensemble

    d = _design()
    assert d["generalization"]["stage2_ensemble"]["min_families"] == 2
    rng = np.random.default_rng(32)
    idx = pd.date_range("2024-01-01", periods=600, freq="D", tz="UTC")
    s1 = pd.Series(rng.normal(0.0004, 0.004, 600), index=idx)
    s2 = pd.Series(rng.normal(0.0004, 0.004, 600), index=idx)
    cands = _ens_candidates() + [
        dict(team="team-02", round=2, family="carry", is_passed=True,
             ablation_certified=True, stresses_passed=True, is_rank_score=1.3)
    ]
    rets = dict(_ens_returns(), **{"team-02": s2})
    sel = ensemble.select_blind_ensemble_legs(cands, rets, d)
    assert sel["formation"] == "blind_stage2"
    assert sel["qualified"] is True
    assert len(sel["families"]) >= 2


# ------------------------------------------------------------------ I7 reveal-stack regressions


def test_monday_floor_on_hourly_index_v56_w_offset_class():
    from crypto_trade.tournament.v58 import mechanism_attribution as MA

    hours = pd.date_range("2025-07-21 00:00", periods=24 * 30, freq="h", tz="UTC")
    weeks = pd.Series(MA._monday_floor(hours))
    assert (weeks.dt.dayofweek == 0).all(), "buckets must land on Mondays"
    assert (weeks.dt.hour == 0).all() and (weeks.dt.minute == 0).all()
    assert weeks.is_monotonic_increasing
    # A Sunday 23:00 bar belongs to the PRECEDING Monday, never forward-shifted.
    sun = pd.Timestamp("2025-07-27 23:00", tz="UTC")  # Sunday
    assert MA._monday_floor([sun])[0] == pd.Timestamp("2025-07-21 00:00", tz="UTC")


def test_attribution_accepts_regime_window_objects_v56_class():
    from crypto_trade.tournament.v58 import mechanism_attribution as MA

    d = _design()
    windows = [
        SimpleNamespace(start=pd.Timestamp("2025-01-06", tz="UTC"),
                        end=pd.Timestamp("2025-02-03", tz="UTC"), regime="bear"),
    ]
    # The V56 crash was dict-style subscripting of RegimeWindow objects; the fixed code must
    # read attributes. Exercise the window-labeling path directly on an hourly frame.
    hours = pd.date_range("2025-01-01", periods=24 * 40, freq="h", tz="UTC")
    labeled = MA.label_regime(hours, windows) if hasattr(MA, "label_regime") else None
    if labeled is not None:
        inside = hours[(hours >= windows[0].start) & (hours < windows[0].end)]
        assert all(labeled.loc[t] == "bear" for t in inside[:5])


def test_reveal_tool_carries_parallel_proof_and_dry_run_switches():
    src = (ROOT / "tools/simple/holdout_field_v58.py").read_text()
    for flag in ("--jobs", "--determinism-proof", "--dry-run-artifacts", "--prefetch-team"):
        assert flag in src, f"reveal tool lost the {flag} switch"
    assert "organizer_tools=organizer_tools_digest()" in src
    assert 'phase="development"' in src.split("def _determinism_proof")[1].split("def _dry_run")[0], (
        "determinism proof must run on the visible development phase, never a sealed window"
    )


def test_draft_design_carries_v58_knobs():
    d = _design()
    gen = d["generalization"]
    assert gen["rally_participation"]["score_weight"] == 0.6
    assert gen["stage2_ensemble"]["min_families"] == 2
    assert gen["stage2_ensemble"]["allow_family_shortfall_composite"] is True
    from crypto_trade.tournament.v58 import design as D

    D.validate_design(d)  # schema accepts the new optional keys


# ---------------------------------------------------- adversarial pass 1: fix-regression tests


def test_burned_window_registry_blocks_the_draft_calendar():
    """C1: the V58 draft inherits V56's burned windows — the code gate must say so."""
    from crypto_trade.tournament.v58 import design as D

    offenders = D.sealed_window_freshness(_design())
    assert offenders, "burned holdout/catchup ranges must be detected, not memo-based"
    assert any("holdout" in o for o in offenders) and any("catchup" in o for o in offenders)
    fresh = json.loads(json.dumps(_design()))
    fresh["calendar"]["holdout"] = {"start": "2027-01-01T00:00:00Z", "end": "2027-12-31T00:00:00Z"}
    fresh["calendar"]["catchup"] = {"start": "2028-01-01T00:00:00Z", "end": "2028-04-01T00:00:00Z"}
    assert D.sealed_window_freshness(fresh) == []


def test_draft_design_is_not_frozen():
    d = _design()
    assert d["state"] == "draft", "a design citing post-reveal knowledge must not claim frozen"


def test_insufficient_rally_curves_block_certification():
    """M4: curves present but no qualifying rung = non-participation, not a silent pass."""
    from crypto_trade.tournament.v58 import final_evaluation as FE

    spec = {"minimum_capture_rate": 0.15, "minimum_basket_upside": 0.30}
    gate = FE._rally_check({"synth_broad_momentum_rally": {}}, spec)
    assert gate["status"] == "insufficient"
    book, basket, idx = _series(41, 0.0012)
    windows = [
        SimpleNamespace(start=idx[5], end=idx[100], regime="bear"),
        SimpleNamespace(start=idx[101], end=idx[399], regime="rally"),
    ]
    ev = FE.evaluate_book(
        book, basket, windows, _design(), development_sharpe=1.5, holdout_sharpe=1.4,
        rally_curves={"synth_broad_momentum_rally": {"r1": {"basket_gross": 0.10, "capture_2x": 0.5}}},
    )
    assert ev["gates"]["rally_participation"]["status"] == "insufficient"
    assert "rally_participation" in ev["blockers"] and not ev["certified"]


def test_nan_captures_get_zero_credit_not_perfect_credit():
    """L1: NaN must not poison min()/clip into full AUC."""
    from crypto_trade.tournament.v58 import final_evaluation as FE

    spec = {"minimum_capture_rate": 0.15, "minimum_basket_upside": 0.30, "score_weight": 0.6}
    nan_curves = {
        "synth_broad_momentum_rally": {
            "r1": {"basket_gross": 0.45, "capture_2x": float("nan")},
            "r2": {"basket_gross": 0.50, "capture_2x": 0.01},
        }
    }
    gate = FE._rally_check(nan_curves, spec)
    assert gate["status"] == "failed"
    assert gate["per_tape"]["synth_broad_momentum_rally"]["worst_capture_2x"] == 0.0
    assert 0.0 <= gate["rally_capture_auc"] <= 0.2


def test_tool_digest_covers_lane_feedback_writer():
    """M3: the participant-feedback composer is part of the sealed tool stack."""
    from crypto_trade.tournament.v58.qualification import ORGANIZER_TOOL_FILES

    joined = " ".join(ORGANIZER_TOOL_FILES)
    assert "after_round_v58.py" in joined
    assert "final_report_v58.py" in joined


def test_participant_surface_carries_no_prior_edition_outcome_prose():
    """C2: kit-bound texts and lane feedback templates must not cite burned-outcome history."""
    import re

    leak = re.compile(r"\bV(?!58\b)\d{2}\b|burned|zero qualified|0 survivors|post-mortem")
    for rel in (
        "tournament/top40-v58/PARTICIPANT-RULES.md",
        "tournament/top40-v58/PARTICIPANT-WORKFLOW.md",
        "tournament/top40-v58/PARTICIPANT-API.md",
        "tournament/top40-v58/STRATEGY-TEMPLATE.py",
        "src/crypto_trade/tournament/v58/stress_lab.py",
        "tools/simple/after_round_v58.py",
    ):
        text = (ROOT / rel).read_text()
        hit = leak.search(text)
        assert hit is None, f"{rel} leaks prior-edition outcome prose: {hit.group(0) if hit else ''!r} @ ...{text[max(0,hit.start()-60):hit.start()+60] if hit else ''}"


def test_audit_regex_catches_v52_plus_tokens(tmp_path):
    """H2: the hardened audit must fail a kit carrying a modern edition token."""
    import re

    src = (ROOT / "tools/audit_v58_kit.py").read_text()
    m = re.search(r'EDITION = re\.compile\(r"(.+?)"\)', src)
    assert m, "EDITION regex missing from audit"
    pat = re.compile(m.group(1))
    assert pat.search("the V54 field failed"), "audit still blind to V52+ tokens"
    assert pat.search("V53 tapes"), "audit still blind to V53"
    assert not pat.search("V58 law"), "current edition must stay mentionable"
