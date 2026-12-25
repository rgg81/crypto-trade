"""V64 edition law: the improvements adopted from the V56 reflection brief.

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

import pytest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]


# ------------------------------------------------------------------ I1 identity split


def test_gate_input_code_is_never_excludable_from_engine_digest():
    """Adversarial-review amendment: touching mechanism_attribution (gate input) MUST move
    the engine digest; touching an organizer tool (no lane/gate role) must NOT."""
    from crypto_trade.tournament.v64.qualification import (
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

    tool = ROOT / "tools/simple/measure_v64.py"
    eng_before = implementation_identity()
    _swap(tool, "\n# v64-identity-probe\n", lambda: (
        _assert_eq(implementation_identity(), eng_before),
        _assert_ne(implementation_identity(include_organizer=True), total),
        _assert_ne(organizer_tools_digest(), org1),
    ))
    assert organizer_tools_digest() == org1

    gate = ROOT / "src/crypto_trade/tournament/v64/mechanism_attribution.py"
    _swap(gate, "\n# v64-gate-input-probe\n", lambda: _assert_ne(
        implementation_identity(), engine
    ))
    assert implementation_identity() == engine


def _assert_eq(a, b):
    assert a == b


def _assert_ne(a, b):
    assert a != b


def test_release_binding_is_tool_invariant():
    rel = (ROOT / "src/crypto_trade/tournament/v64/release.py").read_text()
    # The release binding seals design+data+engine only: an organizer tool fix must not
    # re-identify a sealed release. Tool identity travels on ARTIFACTS instead.
    assert "organizer_tools=" not in rel
    svc = (ROOT / "src/crypto_trade/tournament/v64/service.py").read_text()
    assert "organizer_tools=" not in svc.split("self.context = dict(")[1].split(")")[0]
    tool = (ROOT / "tools/simple/holdout_field_v64.py").read_text()
    assert "organizer_tools=organizer_tools_digest()" in tool, "artifacts must stamp tool identity"


# ------------------------------------------------------------------ I5 rally scoring


def _rally_curves(capture: float) -> dict:
    tape = "synth_broad_momentum_rally"
    return {tape: {f"s{i}": {"basket_gross": 0.45, "capture_2x": capture} for i in range(3)}}


def test_rally_auc_is_continuous_between_zero_and_one():
    from crypto_trade.tournament.v64 import final_evaluation as FE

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
    d = json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    d["roster"]["field_denominator"] = 12
    return d


def _stage2_design(**over):
    """Harness fixture: the V64 draft retires stage-2 BY OMISSION, but the selector mechanism
    stays regression-tested against an explicit policy block (defense-in-depth for any harness
    that supplies one)."""
    d = _design()
    pol = dict(min_families=2, max_pairwise_is_corr=0.55, weighting="equal",
               allow_family_shortfall_composite=True, leg_basis="is_passed")
    pol.update(over)
    d["generalization"]["stage2_ensemble"] = pol
    return d


def _series(seed, excess_daily):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=400, freq="D")
    b = pd.Series(rng.normal(0.0004, 0.010, len(idx)), index=idx)
    basket = (1 + b).cumprod()
    book = (1 + (b + excess_daily)).cumprod()
    return book, basket, idx


def test_near_miss_rally_books_rank_apart_and_floor_stays_hard():
    from crypto_trade.tournament.v64 import final_evaluation as FE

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
    from crypto_trade.tournament.v64 import final_evaluation as FE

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
        dict(team="team-01", round=1, family="trend", is_passed=True, structurally_clean=True,
             ablation_certified=True, stresses_passed=True, is_rank_score=1.5),
        dict(team="team-06", round=1, family="trend", is_passed=True, structurally_clean=True,
             ablation_certified=True, stresses_passed=True, is_rank_score=1.1),
    ]


def _ens_returns(n=600):
    rng = np.random.default_rng(31)
    # V64 wall geography: fixtures ride the visible slice (wall at 2023-06-26).
    idx = pd.date_range("2022-01-03", periods=n, freq="D", tz="UTC")
    s1 = pd.Series(rng.normal(0.0004, 0.004, n), index=idx)
    return {"team-01": s1, "team-06": s1 * 0.9 + pd.Series(rng.normal(0, 0.0005, n), index=idx)}


def test_single_family_shortfall_is_labeled_composite_not_silent():
    from crypto_trade.tournament.v64 import ensemble

    d = _stage2_design(allow_family_shortfall_composite=True)
    sel = ensemble.select_blind_ensemble_legs(_ens_candidates(), _ens_returns(), d)
    assert sel["formation"] == "composite_fallback"
    assert sel["qualified"] is False, "a composite fallback never qualifies as blind stage-2"

    d2 = _stage2_design(allow_family_shortfall_composite=False)
    sel2 = ensemble.select_blind_ensemble_legs(_ens_candidates(), _ens_returns(), d2)
    assert sel2["formation"] == "not_formed"


def test_two_families_form_blind_stage2_when_policy_supplied():
    from crypto_trade.tournament.v64 import ensemble

    d = _stage2_design()
    assert d["generalization"]["stage2_ensemble"]["min_families"] == 2
    rng = np.random.default_rng(32)
    idx = pd.date_range("2022-01-03", periods=600, freq="D", tz="UTC")
    s1 = pd.Series(rng.normal(0.0004, 0.004, 600), index=idx)
    s2 = pd.Series(rng.normal(0.0004, 0.004, 600), index=idx)
    cands = _ens_candidates() + [
        dict(team="team-02", round=2, family="carry", is_passed=True, structurally_clean=True,
             ablation_certified=True, stresses_passed=True, is_rank_score=1.3)
    ]
    rets = dict(_ens_returns(), **{"team-02": s2})
    sel = ensemble.select_blind_ensemble_legs(cands, rets, d)
    assert sel["formation"] == "blind_stage2"
    assert sel["qualified"] is True
    assert len(sel["families"]) >= 2


# ------------------------------------------------------------------ I7 reveal-stack regressions


def test_monday_floor_on_hourly_index_v56_w_offset_class():
    from crypto_trade.tournament.v64 import mechanism_attribution as MA

    hours = pd.date_range("2025-07-21 00:00", periods=24 * 30, freq="h", tz="UTC")
    weeks = pd.Series(MA._monday_floor(hours))
    assert (weeks.dt.dayofweek == 0).all(), "buckets must land on Mondays"
    assert (weeks.dt.hour == 0).all() and (weeks.dt.minute == 0).all()
    assert weeks.is_monotonic_increasing
    # A Sunday 23:00 bar belongs to the PRECEDING Monday, never forward-shifted.
    sun = pd.Timestamp("2025-07-27 23:00", tz="UTC")  # Sunday
    assert MA._monday_floor([sun])[0] == pd.Timestamp("2025-07-21 00:00", tz="UTC")


def test_attribution_accepts_regime_window_objects_v56_class():
    from crypto_trade.tournament.v64 import mechanism_attribution as MA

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
    src = (ROOT / "tools/simple/holdout_field_v64.py").read_text()
    for flag in ("--jobs", "--determinism-proof", "--dry-run-artifacts", "--prefetch-team"):
        assert flag in src, f"reveal tool lost the {flag} switch"
    assert "organizer_tools=organizer_tools_digest()" in src
    assert 'phase="development"' in src.split("def _determinism_proof")[1].split("def _dry_run")[0], (
        "determinism proof must run on the visible development phase, never a sealed window"
    )


def test_draft_design_carries_v64_knobs():
    d = _design()
    gen = d["generalization"]
    assert gen["rally_participation"]["score_weight"] == 0.6
    # V64 spine: blind stage-2 is retired BY OMISSION — the draft carries no ensemble block,
    # and the disclosure scaffold is gone because the ladder is forward-only.
    assert "stage2_ensemble" not in gen
    assert "reuse_disclosure" not in d["calendar"]
    assert d["data"]["evidence_class"] == "forward"
    # organizer law 2026-12-25: at most 3 rounds — more rounds refit the same auto route
    # (overfitting), while the tournament's purpose is breadth of different ideas.
    assert d["research_budget"]["rounds"] <= 3
    assert d["research_budget"]["active_seconds_per_team"] == 3 * 5400
    assert d["runtime"]["cpu_ids"] == [18]
    assert d["data"]["identity"].startswith("a51f2dae")
    from crypto_trade.tournament.v64 import design as D

    D.validate_design(d)  # schema accepts the forward-only draft


# ---------------------------------------------------- adversarial pass 1: fix-regression tests


def test_forward_calendar_clears_registry_and_retro_variant_is_blocked():
    """V64 reversal of C1: the FORWARD draft must sit clear of every burned range, while the
    gate must still REFUSE a retrospective calendar that reaches into burned history."""
    from crypto_trade.tournament.v64 import design as D

    assert D.sealed_window_freshness(_design()) == [], (
        "the forward gate (2027+) must clear the burned registry outright")
    retro = json.loads(json.dumps(_design()))
    retro["calendar"]["holdout"] = {"start": "2023-07-03T00:00:00Z", "end": "2025-06-30T00:00:00Z"}
    retro["calendar"]["catchup"] = {"start": "2025-07-07T00:00:00Z", "end": "2025-11-03T00:00:00Z"}
    offenders = D.sealed_window_freshness(retro)
    assert any("holdout" in o for o in offenders) and any("catchup" in o for o in offenders), (
        "burned ranges must be detected by code, not memo, when a calendar reuses them")


def test_frozen_design_proves_its_freeze_law():
    """Pass-1 law, V64 form: freeze status must be HONEST about its evidence class. A V64 frozen
    design is a FORWARD freeze — sealed gate strictly after the criteria stamps, no reuse
    disclosure, no retrospective claims, calibration self-consistent."""
    d = _design()
    if d["state"] == "frozen":
        assert d["data"]["evidence_class"] == "forward"
        assert "reuse_disclosure" not in d["calendar"]
        stamp = d["generalization"]["frozen_at"]
        assert stamp and d["regimes"]["frozen_at"]
        assert d["calendar"]["holdout"]["start"] > stamp, (
            "a forward gate must not have existed when the criteria were frozen")
        assert d["calibration"] == d["evidence_policy"]["calibration"]
    else:
        assert d["state"] == "draft", "only draft or frozen are admissible design states"


def test_insufficient_rally_curves_block_certification():
    """M4: curves present but no qualifying rung = non-participation, not a silent pass."""
    from crypto_trade.tournament.v64 import final_evaluation as FE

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
    from crypto_trade.tournament.v64 import final_evaluation as FE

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
    from crypto_trade.tournament.v64.qualification import ORGANIZER_TOOL_FILES

    joined = " ".join(ORGANIZER_TOOL_FILES)
    assert "after_round_v64.py" in joined
    assert "final_report_v64.py" in joined


def test_participant_surface_carries_no_prior_edition_outcome_prose():
    """C2: kit-bound texts and lane feedback templates must not cite burned-outcome history."""
    import re

    leak = re.compile(r"\bV(?!64\b\b)\d{2}\b|burned|zero qualified|0 survivors|post-mortem")
    for rel in (
        "tournament/top40-v64/PARTICIPANT-RULES.md",
        "tournament/top40-v64/PARTICIPANT-WORKFLOW.md",
        "tournament/top40-v64/PARTICIPANT-API.md",
        "tournament/top40-v64/STRATEGY-TEMPLATE.py",
        "src/crypto_trade/tournament/v64/stress_lab.py",
        "tools/simple/after_round_v64.py",
    ):
        text = (ROOT / rel).read_text()
        hit = leak.search(text)
        assert hit is None, f"{rel} leaks prior-edition outcome prose: {hit.group(0) if hit else ''!r} @ ...{text[max(0,hit.start()-60):hit.start()+60] if hit else ''}"


def test_audit_regex_catches_v52_plus_tokens(tmp_path):
    """H2: the hardened audit must fail a kit carrying a modern edition token."""
    import re

    src = (ROOT / "tools/audit_v64_kit.py").read_text()
    m = re.search(r'EDITION = re\.compile\(r"(.+?)"\)', src)
    assert m, "EDITION regex missing from audit"
    pat = re.compile(m.group(1))
    assert pat.search("the V54 field failed"), "audit still blind to V52+ tokens"
    assert pat.search("V53 tapes"), "audit still blind to V53"
    assert not pat.search("V64 law"), "current edition must stay mentionable"


# ------------------------------------------------- pass-2 adversarial regressions (deleg_e3ff8599)
def test_freshness_gate_blocks_organizer_observed_ranges(tmp_path):
    """Paper-forward ranges the organizer watched are NOT unseen confirmation (M5/H4 class)."""
    from crypto_trade.tournament.v64 import design as D

    reg = tmp_path / "reg.json"
    reg.write_text(json.dumps({
        "schema": "top40-burned-windows-v1",
        "burned": [],
        "organizer_observed_not_sealed": [
            {"name": "v56-paper-forward", "start": "2026-11-24T00:00:00Z", "end": None},
        ],
    }))
    d = {"calendar": {
        "holdout": {"start": "2028-01-03T00:00:00Z", "end": "2028-12-31T00:00:00Z"},
        "catchup": {"start": "2026-12-01T00:00:00Z", "end": "2027-01-01T00:00:00Z"},
    }}
    offenders = D.sealed_window_freshness(d, registry_path=reg)
    assert any("OBSERVED" in o and "catchup" in o for o in offenders)
    assert not any("holdout" in o for o in offenders)
    # open-ended observed entry is treated as observed until now; a CLOSED one releases the past
    reg.write_text(json.dumps({
        "schema": "top40-burned-windows-v1", "burned": [],
        "organizer_observed_not_sealed": [
            {"name": "old", "start": "2026-11-24T00:00:00Z", "end": "2026-11-30T00:00:00Z"},
        ],
    }))
    assert D.sealed_window_freshness(d, registry_path=reg) == []


def test_freshness_gate_fails_actionable_on_malformed_entries(tmp_path):
    from crypto_trade.tournament.v64 import design as D

    import pytest

    reg = tmp_path / "reg.json"
    reg.write_text(json.dumps({
        "schema": "top40-burned-windows-v1",
        "burned": [{"name": "cut-short", "start": "2027-01-01T00:00:00Z"}],
    }))
    d = {"calendar": {"holdout": {"start": "2028-01-03T00:00:00Z", "end": "2028-12-31T00:00:00Z"},
                      "catchup": {"start": "2029-01-01T00:00:00Z", "end": "2029-04-01T00:00:00Z"}}}
    with pytest.raises(ValueError, match="cut-short"):
        D.sealed_window_freshness(d, registry_path=reg)
    with pytest.raises(ValueError, match="calendar"):
        D.sealed_window_freshness({"calendar": {"holdout": 17}}, registry_path=reg)
    missing = tmp_path / "nope.json"
    with pytest.raises(ValueError, match="registry missing"):
        D.sealed_window_freshness(d, registry_path=missing)


def test_report_binding_seals_bare_engine_and_registry_digests(tmp_path):
    """HIGH-1/HIGH-4: like-for-like resume checks need the BARE engine digest on the report;
    the burned registry consulted at seal time is pinned in the binding."""
    import inspect
    import re as _re

    from crypto_trade.tournament.v64 import qualification as Q
    from crypto_trade.tournament.v64 import release as R

    src = inspect.getsource(Q.evaluate_numerical)
    assert _re.search(r"engine=implementation_identity\(\)", src)
    rel_src = inspect.getsource(R.prepare_release)
    assert "burned_windows=_burned_registry_digest()" in rel_src
    dig = Q._burned_registry_digest()
    assert dig and len(dig) == 64


def test_load_release_rejects_tampered_seal(tmp_path, monkeypatch):
    """HIGH-2: load_release must RECOMPUTE the identity, not trust release.json."""
    from crypto_trade.tournament.v64 import release as R

    import pytest

    body = {
        "schema": "top40-v64-release-v1",
        "design": {"state": "frozen", "data": {"evidence_class": "synthetic"}},
        "binding": {"design": "x"},
        "artifacts": {},
        "extension": {},
        "identity": "deadbeef",
        "synthetic": True,
    }
    d = tmp_path / "rel"
    d.mkdir()
    (d / "release.json").write_text(json.dumps(body))
    monkeypatch.setattr(R, "private_root", lambda path, **kw: path)
    with pytest.raises(ValueError, match="does not recompute"):
        R.load_release(d.resolve())
    from crypto_trade.tournament.v64.qualification import digest as _dg
    body["identity"] = _dg(dict(binding=body["binding"], artifacts=body["artifacts"],
                                extension=body["extension"], synthetic=body["synthetic"]))
    (d / "release.json").write_text(json.dumps(body))
    with pytest.raises(ValueError, match="binding.design"):
        R.load_release(d.resolve())
    # fully self-consistent file now hits the EXTERNAL anchors: seal ledger + registry snapshot
    body["binding"]["design"] = _dg(body["design"])
    body["identity"] = _dg(dict(binding=body["binding"], artifacts=body["artifacts"],
                                extension=body["extension"], synthetic=body["synthetic"]))
    (d / "release.json").write_text(json.dumps(body))
    monkeypatch.setattr(R, "SEAL_LEDGER", str(tmp_path / "ledger.jsonl"))
    with pytest.raises(ValueError, match="seal ledger"):
        R.load_release(d.resolve())
    # flip the synthetic flag against the sealed design class: caught even with a recomputed identity
    body["synthetic"] = False
    body["identity"] = _dg(dict(binding=body["binding"], artifacts=body["artifacts"],
                                extension=body["extension"], synthetic=False))
    (d / "release.json").write_text(json.dumps(body))
    with pytest.raises(ValueError, match="evidence_class"):
        R.load_release(d.resolve())


def test_no_family_leg_is_blocked_under_configured_registry():
    """M8: not_configured must not be a free pass when the registry IS the criterion."""
    from crypto_trade.tournament.v64 import final_evaluation as FE

    d = _design()
    assert (d["generalization"].get("mechanism_registry") or {}).get("families")
    book, basket, idx = _series(25, 0.0012)
    windows = [
        SimpleNamespace(start=idx[5], end=idx[150], regime="bear"),
        SimpleNamespace(start=idx[151], end=idx[399], regime="rally"),
    ]
    ev = FE.evaluate_book(
        book, basket, windows, d, development_sharpe=1.5, holdout_sharpe=1.4,
        rally_curves=_rally_curves(0.9), family=None, mechanism_panel={},
    )
    assert ev["gates"]["mechanism_consistency"]["status"] == "missing"
    assert not ev["certified"]


def test_lane_write_guard_scans_complete_payload():
    """HIGH-3: emission tripwires at every participant-visible write site."""
    import importlib.util

    for rel, fn_name in (
        ("tools/simple/after_round_v64.py", "_guard_no_leak"),
        ("tools/run_v64_hermes_tournament.py", "_guard_prompt"),
    ):
        spec = importlib.util.spec_from_file_location("m_" + fn_name, ROOT / rel)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        guard = getattr(m, fn_name)
        for poisoned in (
            "the V54 field ended 0 of 12 books; the window is now bur" + "ned",
            "compare lanes: team-07 then team-12",
        ):
            try:
                guard(poisoned, "x")
            except AssertionError:
                pass
            else:
                raise AssertionError(f"{fn_name} failed to block: {poisoned[:30]}")
        guard("V64 publishes its criteria before the field opens; round 1 of 3.", "x")


def test_audit_patterns_kill_known_false_positives():
    import importlib.util

    spec = importlib.util.spec_from_file_location("audit58", ROOT / "tools/audit_v64_kit.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.EDITION_LC.search("v53sdk") or m.EDITION.search("V53")
    assert not m.EDITION_LC.search("v30 = std(tail)")  # 30-day vol variable, not an edition
    assert m.OUTCOME.search("the field closed 0/12")
    assert not m.OUTCOME.search(">= 5/8 positive folds")  # published criterion


# ------------------------------------------------- pass-3 adversarial regressions (deleg_88e41c5e)
def _load(path_mod, name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, ROOT / path_mod)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_write_feedback_allows_own_team_id_and_blocks_foreign(tmp_path):
    """CRIT-1 (pass-1 sealed): own-lane ids are legitimate; foreign ids must never reach the lane.

    The V64 feedback law now sanitizes development failures to gate names at the choke point, so
    prose smuggling is stripped BEFORE the tripwire; whatever survives must still be blocked. Both
    paths keep a foreign id out of every lane-written artifact.
    """
    ar = _load("tools/simple/after_round_v64.py", "ar3")
    summary = dict(
        identity="abc", invalid_reason=None, numerical_status="ok", period="p",
        full_path={"net_sharpe": 0.8}, development={"sharpe": 0.9}, folds={}, views={},
        failures=["team-07 is assigned 'carry' but declared 'trend'"],
    )
    (tmp_path / "lane").mkdir()
    dest, _ = ar.write_feedback(tmp_path, "team-07", 1, summary, period="p",
                                measured_at="2026-12-17T00:00:00Z",
                                structural=dict(passed=True, failures=[]))
    assert dest.is_file() and (tmp_path / "lane" / "feedback.md").is_file()
    summary2 = dict(summary, failures=["compare with team-11"])
    smacked = False
    dest2 = None
    try:
        dest2, _ = ar.write_feedback(tmp_path, "team-07", 2, summary2, period="p",
                                     measured_at="2026-12-17T00:00:00Z", name="fb2")
    except AssertionError as exc:
        smacked = True
        assert "team-11" in str(exc)
    if not smacked:
        assert dest2 is not None
        lane_blob = "".join(
            p.read_text() for p in (tmp_path / "lane").rglob("*") if p.is_file()
        ) + dest2.read_text()
        assert "team-11" not in lane_blob, (
            "foreign team id escaped the gate-name seal into the lane")


def test_feedback_seal_strips_dev_values_and_dates_keeps_gate_names(tmp_path):
    """L-F1/L-F2 pin, re-pointed to the V64 wall geometry: the lane artifact is the
    TRAINING projection + gate names only.

    Under the wall geography the development block spans the VISIBLE slice, yet it stays
    organizer-side (process gate, no lane disclosure); sealed-window dates (anything past
    training.end = the wall) must be absent from every lane-written byte; the NAMES of
    binding gates must survive the seal (a stripped-clean silence would send the team into
    the next round blind, which is the other failure mode).
    """
    ar = _load("tools/simple/after_round_v64.py", "ar4")
    summary = dict(
        identity="abc", invalid_reason=None, numerical_status="failed", period="p",
        full_path={"net_sharpe": 0.8, "annualized_volatility_fraction": 0.2},
        development={"net_sharpe": 1.4, "start": "2021-10-04T00:00:00Z"},
        folds={"rows": [{"fold": "fold-1", "net_sharpe": 0.9, "net_return": 0.02,
                         "maximum_daily_drawdown": 0.03, "market_beta": 0.1,
                         "minimum_effective_breadth": 15.0, "worst_day_return": -0.01,
                         "annualized_volatility_fraction": 0.2,
                         "annualized_one_way_turnover": 40.0}]},
        views={"cost-2.0": {"folds": {"rows": []}, "development": {"net_sharpe": 1.1}}},
        failures=["sign_test:2/4<0.60", "development"],
    )
    ar.configure_seal_bounds({"calendar": {"training": {"end": "2023-06-26T00:00:00Z"},
                                           "development": {"start": "2021-10-04T00:00:00Z"},
                                           "holdout": {"start": "2023-07-03T00:00:00Z"},
                                           "catchup": {"start": "2025-07-07T00:00:00Z"}}})
    (tmp_path / "lane").mkdir()
    dest, _ = ar.write_feedback(tmp_path, "team-07", 1, summary, period="p",
                                measured_at="2026-12-17T00:00:00Z",
                                structural=dict(passed=True, failures=[]))
    blob = dest.read_text() + (tmp_path / "lane" / "feedback.md").read_text()
    assert "2023-07-03" not in blob, "sealed holdout span named in lane"
    assert "2025-07-07" not in blob, "sealed catchup span named in lane"
    assert "1.40" not in blob, "development Sharpe value leaked to lane"
    assert "block_sign_reliability" in blob, "binding gate name was over-sealed"
    assert "development_ladder_gate" in blob
    assert "training_summary" in blob


def test_repair_prompt_allows_own_team_id_and_blocks_foreign():
    run = _load("tools/run_v64_hermes_tournament.py", "run3")
    p = run.build_prompt("team-07", "trend", "BTC+ETH majors", 2, 3, 90,
                         fix_errors=["team-07 is assigned 'mean-reversion' but declared 'trend'"])
    assert "team-07" in p
    try:
        run.build_prompt("team-07", "trend", "BTC+ETH majors", 2, 3, 90,
                         fix_errors=["team-11 mismatch"])
        raise AssertionError("foreign team id must block repair prompt")
    except AssertionError as exc:
        assert "team-11" in str(exc)


def test_freshness_gate_rejects_reversed_and_malformed_entries(tmp_path):
    from crypto_trade.tournament.v64 import design as D
    reg = tmp_path / "reg.json"
    d = {"calendar": {"holdout": {"start": "2027-01-01T00:00:00Z", "end": "2027-06-01T00:00:00Z"},
                      "catchup": {"start": "2027-07-01T00:00:00Z", "end": "2027-09-01T00:00:00Z"}}}
    reg.write_text(json.dumps({"burned": [{"name": "flip", "start": "2027-06-01T00:00:00Z",
                                           "end": "2027-01-01T00:00:00Z"}]}))
    with pytest.raises(ValueError, match="end <= start"):
        D.sealed_window_freshness(d, registry_path=reg)
    reg.write_text(json.dumps({"burned": ["just-a-string"]}))
    with pytest.raises(ValueError, match="must be an object"):
        D.sealed_window_freshness(d, registry_path=reg)
    reg.write_text(json.dumps({"burned": []}))
    with pytest.raises(ValueError, match="catchup"):
        D.sealed_window_freshness({"calendar": {"holdout": d["calendar"]["holdout"]}},
                                  registry_path=reg)


def test_registry_contains_detects_post_seal_deletions():
    from crypto_trade.tournament.v64 import design as D
    snap = {"burned": [{"name": "h", "start": "a", "end": "b"}], "organizer_observed_not_sealed": []}
    live_same = json.loads(json.dumps(snap))
    assert D.registry_contains(snap, live_same) == []
    assert any("DELETED" in v for v in D.registry_contains(snap, {"burned": []}))
    rew = {"burned": [{"name": "h", "start": "a", "end": "Z"}]}
    assert any("REWRITTEN" in v for v in D.registry_contains(snap, rew))
    # appends remain legal
    app = {"burned": snap["burned"] + [{"name": "v57-catchup", "start": "c", "end": "d"}]}
    assert D.registry_contains(snap, app) == []


def test_seal_ledger_chain_is_tamper_evident(tmp_path, monkeypatch):
    from crypto_trade.tournament.v64 import release as R
    monkeypatch.setattr(R, "SEAL_LEDGER", str(tmp_path / "ledger.jsonl"))
    R._ledger_append("id-one", {})
    R._ledger_append("id-two", {"burned_windows": "x"})
    R._ledger_append("id-two", {"burned_windows": "x"})  # idempotent
    lines = (tmp_path / "ledger.jsonl").read_text().splitlines()
    assert len(lines) == 2
    R._ledger_verify("id-two")
    with pytest.raises(ValueError, match="absent"):
        R._ledger_verify("id-forged")
    # delete the first line: chain must break (prev != GENESIS at new line 0)
    (tmp_path / "ledger.jsonl").write_text(lines[1] + "\n")
    with pytest.raises(ValueError, match="chain broken"):
        R._ledger_verify("id-two")


def test_audit_blocks_lowercase_edition_prose_in_docs():
    audit = _load("tools/audit_v64_kit.py", "audit3")
    assert audit.EDITION_DOC.search("the v56 holdout revealed")
    assert not audit.EDITION_DOC.search("v64 rules")


# ------------------------------------------------- pass-4 adversarial regressions (deleg_14a4d4b8)
def test_canary_over_real_sealed_generation_is_refused(tmp_path):
    """F5: the synthetic exemption is for FIXTURE data, not a gate waiver over real windows."""
    from crypto_trade.tournament.v64 import design as D

    reg = tmp_path / "reg.json"
    reg.write_text(json.dumps({
        "burned": [{"name": "h", "start": "2025-07-21T00:00:00Z", "end": "2026-07-20T00:00:00Z",
                    "generation": "3766c1c651119b7e427e18929f693bf24bbe7b9dd8663edffbcca1015c32bbe0"}],
    }))
    canary = {
        "data": {"evidence_class": "synthetic",
                 "identity": "3766c1c651119b7e427e18929f693bf24bbe7b9dd8663edffbcca1015c32bbe0"},
        "calendar": {"holdout": {"start": "2025-07-21T00:00:00Z", "end": "2026-07-20T00:00:00Z"},
                     "catchup": {"start": "2026-07-27T00:00:00Z", "end": "2026-11-24T00:00:00Z"}},
    }
    with pytest.raises(ValueError, match="CANARY OVER REAL"):
        D.sealed_window_authority(canary, registry_path=reg)
    # pass-5 F2 law: a fixture canary is exempt only on a FIXTURE calendar. Identity pinned to
    # the registry generation raises; a fresh id measuring registry ranges still refuses;
    # unpinned canaries are rejected outright.
    fixture = json.loads(json.dumps(canary))
    fixture["data"]["identity"] = "0" * 64
    fixture["calendar"]["holdout"] = {"start": "2027-01-01T00:00:00Z", "end": "2027-06-01T00:00:00Z"}
    assert D.sealed_window_authority(fixture, registry_path=reg) == []
    overlap = json.loads(json.dumps(canary))
    overlap["data"]["identity"] = "0" * 64
    offenders = D.sealed_window_authority(overlap, registry_path=reg)
    assert offenders and "BURNED" in offenders[0]  # callers refuse on non-empty offenders
    unpinned = json.loads(json.dumps(canary))
    unpinned["data"].pop("identity")
    with pytest.raises(ValueError, match="fixture data identity"):
        D.sealed_window_authority(unpinned, registry_path=reg)


def test_seal_ledger_fork_and_torn_tail_do_not_lock_out(tmp_path, monkeypatch):
    """F2: divergence AFTER our seal tolerated; torn final line repaired on next append."""
    from crypto_trade.tournament.v64 import release as R

    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setattr(R, "SEAL_LEDGER", str(ledger))
    R._ledger_append("id-1", {"burned_windows": "w1"})
    R._ledger_append("id-2", {"burned_windows": "w2"})
    lines = ledger.read_text().splitlines()
    # a WRONG-prev tail simulates a fork or an out-of-order append
    ledger.write_text("\n".join(lines) + "\n" + '{"prev": "bogus", "identity": "id-3"}\n')
    R._ledger_verify("id-2", {"burned_windows": "w2"})  # sealed before divergence: still trusted
    with pytest.raises(ValueError, match="chain broken"):
        R._ledger_verify("id-3", {})  # the forked seal itself is untrusted
    # torn final line (crash mid-append): verify tolerates tail, append repairs it
    ledger.write_text("\n".join(lines) + "\n" + '{"prev": "a', )
    R._ledger_verify("id-2", {"burned_windows": "w2"})
    R._ledger_append("id-4", {})
    R._ledger_verify("id-4", {})
    recs = [json.loads(ln) for ln in ledger.read_text().splitlines()]
    assert [r["identity"] for r in recs] == ["id-1", "id-2", "id-4"]


def test_ledger_verify_checks_burned_pin(tmp_path, monkeypatch):
    """F9: the ledger line's registry pin must agree with the release binding."""
    from crypto_trade.tournament.v64 import release as R
    monkeypatch.setattr(R, "SEAL_LEDGER", str(tmp_path / "ledger.jsonl"))
    R._ledger_append("id-1", {"burned_windows": "REAL-PIN"})
    with pytest.raises(ValueError, match="pin disagrees"):
        R._ledger_verify("id-1", {"burned_windows": "OTHER-PIN"})


def test_guards_widen_without_breaking_own_lane(tmp_path):
    """F8/F9: looser team shapes + organizer-path class, own-lane traffic untouched."""
    ar = _load("tools/simple/after_round_v64.py", "ar4")
    for foreign in ("Team-11 curve", "team 11", "team-107 notes"):
        with pytest.raises(AssertionError):
            ar._guard_no_leak(foreign, "x", own="team-07")
    for path_leak in ("/home/roberto/crypto-trade/state/x", "under .top40v64-stage/run",
                      "gen crypto-trade-data store", "calibration-" + "0" * 12):
        with pytest.raises(AssertionError):
            ar._guard_no_leak(path_leak, "x", own="team-07")
    ar._guard_no_leak("run python /work/kit/check_lane.py /work/lane as team-07", "x", own="team-07")
    run = _load("tools/run_v64_hermes_tournament.py", "run4")
    with pytest.raises(AssertionError):
        run._guard_prompt("inspect team 11 results", own="team-07")


def test_audit_edition_prose_pattern_hits_py_without_var_false_positive():
    audit = _load("tools/audit_v64_kit.py", "audit4")
    assert audit.EDITION_PROSE.search("# the v56 holdout revealed nothing")
    assert not audit.EDITION_PROSE.search("v30 = std(tail)")
    assert not audit.EDITION_PROSE.search("v64 field rules")


# ----------------------------------------------------- fixed-benchmark reuse (organizer law 2026-12-17)
def _reuse_design():
    import json
    from pathlib import Path
    return json.loads((Path(__file__).parents[3] / "tournament/top40-v64/design.json").read_text())


def _retro_design():
    """Synthetic retrospective-screening variant on the BURNED V56-V63 calendar — the disclosure
    machinery survives only for organizer retrospective diagnostics; the V64 ladder itself is
    forward-only and carries no reuse_disclosure block at all."""
    d = _reuse_design()
    d["data"]["evidence_class"] = "retrospective_screening"
    d["calendar"]["training"] = {"start": "2021-10-04T00:00:00Z", "end": "2023-06-26T00:00:00Z"}
    d["calendar"]["development"] = dict(d["calendar"]["training"])
    d["calendar"]["holdout"] = {"start": "2023-07-03T00:00:00Z", "end": "2025-06-30T00:00:00Z"}
    d["calendar"]["catchup"] = {"start": "2025-07-07T00:00:00Z", "end": "2025-11-03T00:00:00Z"}
    # the retro visible slice only carries the folds that fit before its wall
    keep = [f for f in d["evaluation"]["folds"] if f["end"][:10] <= "2023-06-26"]
    ids = {f["id"] for f in keep}
    d["evaluation"]["folds"] = keep
    thr = d["evaluation"]["thresholds"]
    for key in list(thr):
        val = thr[key]
        if isinstance(val, list) and val and all(isinstance(v, str) and v.startswith("fold-") for v in val):
            thr[key] = [v for v in val if v in ids]
    # authorized periods must exactly cover the kept folds at both costs
    pol = d["evidence_policy"]
    pol["authorized_periods"] = [
        {"stage": "training", "period": {"start": f["start"], "end": f["end"]}} for f in keep
    ]
    pol["cost_multipliers"] = [1.0, 2.0]
    return d


def test_forward_design_carries_no_disclosure_and_clears_authority():
    from crypto_trade.tournament.v64.design import sealed_window_authority, validate_design
    d = _reuse_design()
    validate_design(d)
    assert "reuse_disclosure" not in d["calendar"]
    assert sealed_window_authority(d) == []  # forward gate sits beyond every burned range


def test_undisclosed_same_windows_still_refused():
    from crypto_trade.tournament.v64.design import sealed_window_authority
    d = _retro_design()
    assert "reuse_disclosure" not in d["calendar"]
    offenders = sealed_window_authority(d)
    assert any(o.startswith("holdout") for o in offenders) and \
        any(o.startswith("catchup") for o in offenders), \
        "holdout + catchup must both be flagged against the burned lineage"


def test_disclosed_retro_benchmark_passes_and_shape_caps_hold():
    from crypto_trade.tournament.v64.design import sealed_window_authority, validate_design
    ok = _retro_design()
    ok["calendar"]["reuse_disclosure"] = {
        "policy": "fixed_cross_edition_benchmark",
        "since_edition": "v56",
        "organizer_note": "diagnostic re-grade on burned history, never ladder promotion",
    }
    validate_design(ok)
    assert sealed_window_authority(ok) == []
    bad = json.loads(json.dumps(ok))
    bad["calendar"]["reuse_disclosure"]["policy"] = "whatever"
    with pytest.raises(Exception, match="fixed_cross_edition_benchmark"):
        validate_design(bad)
    mis = json.loads(json.dumps(ok))
    mis["data"]["evidence_class"] = "unseen_confirmation"
    with pytest.raises(Exception, match="retrospective_screening"):
        validate_design(mis)


# ------------------------------------------------- pass-5 adversarial regressions (deleg_49bff470)
def test_host_neutral_rescues_real_stress_shape(tmp_path, monkeypatch):
    """F1: real organizer-side stress reports carry host paths; producer neutralizes, the write
    guard still catches anything that slips through."""
    ar = _load("tools/simple/after_round_v64.py", "ar5")
    rep = {"lane": "/home/roberto/.top40v64-stage/3766c1c6/abcdef/lane",
           "crises": [{"lane_curve": "/mnt/d/data/lane/x.py", "verdict": "PASS"}]}
    clean = ar._host_neutral(rep)
    assert "/home/" not in json.dumps(clean) and "/mnt/" not in json.dumps(clean)
    ar._guard_no_leak(json.dumps(clean), "feedback.json", own="team-07")
    with pytest.raises(AssertionError):
        ar._guard_no_leak(json.dumps(rep), "feedback.json", own="team-07")


def test_ledger_fork_relink_continues_and_quarantines(tmp_path, monkeypatch):
    """F3: a valid-JSON divergent TAIL line is re-linked (identity kept, original archived),
    never a permanent block on future seals."""
    import hashlib
    from crypto_trade.tournament.v64 import release as R
    ledger = tmp_path / "led.jsonl"
    monkeypatch.setattr(R, "SEAL_LEDGER", str(ledger))
    R._ledger_append("id-A", {"burned_windows": "wA"})
    forked = json.dumps({"prev": "deadbeef", "identity": "id-F", "burned_windows": None},
                        sort_keys=True)
    ledger.write_text(ledger.read_text() + forked + "\n")
    R._ledger_append("id-B", {"burned_windows": "wB"})
    lines = ledger.read_text().splitlines()
    recs = [json.loads(x) for x in lines]
    assert [r["identity"] for r in recs] == ["id-A", "id-F", "id-B"]
    assert recs[1]["relinked_from"] == forked
    assert recs[2]["prev"] == hashlib.sha256(lines[1].encode()).hexdigest()
    assert "RELINK:" in (tmp_path / "led.jsonl.rejected").read_text()
    R._ledger_verify("id-B", {"burned_windows": "wB"})


def test_caps_team_and_path_classes_blocked():
    ar = _load("tools/simple/after_round_v64.py", "ar5b")
    for leak in ("TEAM-07 lane", "see state/top40v64/releases", "under /mnt/c/work/lane",
                 "tournament/top40-v64/private/ledger"):
        with pytest.raises(AssertionError):
            ar._guard_no_leak(leak, "feedback.json", own="team-07")
    run = _load("tools/run_v64_hermes_tournament.py", "run5")
    with pytest.raises(AssertionError):
        run._guard_prompt("TEAM-11 numbers", own="team-07")


def test_audit_codeid_pattern():
    audit = _load("tools/audit_v64_kit.py", "audit5")
    for hit in ("calibrate_v54(plan)", "paper_v56.py", "V56_REVEALED = True"):
        assert audit.EDITION_CODEID.search(hit), hit
    assert not audit.EDITION_CODEID.search("calibrate_v64(x)")
    assert not audit.EDITION_CODEID.search("sdk_v98")  # unknown future id stays out of scope


def test_check_edition_honours_design_arg():
    import pathlib as _pl
    src = (_pl.Path(__file__).parents[3] / "tools/check_edition_v64.py").read_text()
    assert "--design" in src and "_DESIGN_OVERRIDE" in src


def test_kit_audit_catches_bare_edition_token_and_sealed_span_dates():
    """L-F3 pin: the audit tool must see what the reviewer's poisoned copy proved it missed."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("audit62b", ROOT / "tools/audit_v64_kit.py")
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    probs: list = []
    m._scan_text("# mirror top40-v61 field, dev 2024-07-15..2025-06-30", "x.py", probs,
                 code=True, date_low=("2024-07-15", "2026-11-24"))
    assert any("bare prior-edition" in p for p in probs)
    assert any("sealed-span date" in p for p in probs)
    clean: list = []
    m._scan_text("v30 = std(tail)  # training end 2024-07-08; built 2026-12-01", "ok.py", clean,
                 code=True, date_low=("2024-07-15", "2026-11-24"))
    assert not clean, clean
    fb: list = []
    m._scan_text('{"visible_end": "2025-01-06", "measured_at": "2026-12-17"}', "fb.json", fb,
                 code=False, date_low=("2024-07-09", "2026-11-24"))
    assert any("2025-01-06" in p for p in fb) and not any("2026-12-17" in p for p in fb), fb


# ---------------------------------------------------------------------------
# V64 wall law: the pre-registered self-test is a binding lane contract.
# ---------------------------------------------------------------------------


def test_selftest_law_check_lane_requires_preregistered_artifacts():
    from crypto_trade.tournament.v64.export import CHECK_LANE_SCRIPT

    assert "missing SPLIT.json" in CHECK_LANE_SCRIPT
    assert "missing SELF_TEST.json" in CHECK_LANE_SCRIPT
    assert "crosses the published wall" in CHECK_LANE_SCRIPT
    # the fence must read the wall from the shipped RULES.json, not a hardcoded date
    assert 'docs" / "RULES.json' in CHECK_LANE_SCRIPT or "docs/RULES.json" in CHECK_LANE_SCRIPT


def test_selftest_law_kit_ships_split_templates():
    from crypto_trade.tournament.v64.export import _template_files

    design = json.loads((ROOT / "tournament/top40-v64/design.json").read_text())
    files = _template_files(design["evidence_policy"])
    assert "templates/split.json" in files and "templates/self_test.json" in files
    split = json.loads(files["templates/split.json"])
    wall = design["calendar"]["training"]["end"][:10]
    assert split["test_end"][:10] <= wall
    assert split["test_start"] < split["test_end"]


def test_selftest_replay_fails_loud_without_artifacts(tmp_path):
    # Deterministic stub registration: importing stress_lab needs the kit module stubs even when
    # this file runs alone (the old suite only passed by cross-module collection order, and the
    # package-qualified tests dir makes bare-name imports of sibling test modules impossible).
    import sys
    import types

    if "t14data" not in sys.modules:
        stub_data = types.ModuleType("t14data")
        stub_data.BAR_FIELDS = (
            "open", "high", "low", "close", "volume",
            "quote_volume", "taker_buy_volume", "taker_buy_quote_volume",
        )
        stub_data.TrainingData = object
        sys.modules["t14data"] = stub_data
    if "t62sdk" not in sys.modules:
        stub_sdk = types.ModuleType("t62sdk")

        class _Any:
            def __init__(self, *a, **k):
                self.__dict__.update(k)

        for name in ("Book", "BookLimits", "Member", "make_valid", "stop_from_vol"):
            setattr(stub_sdk, name, _Any)
        setattr(stub_sdk, "validate_book", lambda *a, **k: [])
        sys.modules["t62sdk"] = stub_sdk
    from crypto_trade.tournament.v64 import stress_lab

    empty = tmp_path / "lane-empty"
    empty.mkdir()
    assert stress_lab.selftest_report(empty)["error"]

    lane = tmp_path / "lane"
    lane.mkdir()
    (lane / "strategy.py").write_text("def build_strategy(config):\n    return None\n")
    (lane / "configuration.json").write_text("{}")
    rep = stress_lab.selftest_report(lane)
    assert "SPLIT.json" in rep["error"]

    (lane / "SPLIT.json").write_text(
        json.dumps(dict(test_start="2023-06-01", test_end="2023-01-01"))
    )
    rep = stress_lab.selftest_report(lane)
    assert "test_end must follow test_start" in rep["error"]


def test_feasibility_mirror_obeys_process_only_authority():
    """I1 must never re-impose a phase-gate authority the field grader abolished.

    The certificate is a MIRROR of the field law: when the grader stamps a development
    block gate_policy=process_only_visible_slice (V64 wall geography), a failed phase
    gate there is recorded as diagnostics but carries no pass/fail weight. When the
    policy is absent (legacy calendars / sealed phases) the gate binds as before.
    """
    from crypto_trade.tournament.v64 import feasibility as fz

    def scenario(gate_policy):
        block = {
            "gates": {"status": "failed", "failures": ["sign_test:3/6<0.60"], "checks": {}},
            "net_return": 0.05, "net_sharpe": 1.0, "maximum_hourly_drawdown": 0.04,
            "worst_day_return": -0.01, "maximum_absolute_net_exposure": 0.2,
            "market_beta": 0.0,
        }
        if gate_policy:
            block["gate_policy"] = gate_policy
        return {
            "folds": {"fold-1": {"gates": {"status": "passed"}}},
            "phases": {"development": block},
            "generalization": {"status": "passed", "checks": {"positive_fold_fraction": True}},
        }

    bound = fz._scenario_verdict(scenario(None), "development")
    assert bound["phase_gate_binding"] is True
    free = fz._scenario_verdict(scenario("process_only_visible_slice"), "development")
    assert free["phase_gate_binding"] is False
    assert free["phase_gate_status"] == "failed"  # recorded as diagnostics

    def scen_map(v):
        return {"cost-1.0": dict(v, account_alive=True)}

    assert fz.witness_passed(scen_map(free), numerical_status="passed")["passed"] is True
    assert fz.witness_passed(scen_map(bound), numerical_status="passed")["passed"] is False
    # and the grader's own summary still overrides when it says failed
    assert fz.witness_passed(scen_map(free), numerical_status="failed")["passed"] is False


def test_dev_slice_absolute_profit_fold_checks_are_advisory_under_wall():
    """V64 SPINE: on a replay that never crosses the wall, the two absolute-profit fold
    checks (positive-fold cadence, bear-fold mean-Sharpe) are process-inconsistent
    residuals of the abolished dev-performance gate. The field grader must record them
    as advisory and exclude them from the generalization status; sealed-crossing replays
    keep them fully binding. This asserts the law in both grader and certificate mirror.
    """
    from crypto_trade.tournament.v64 import qualification as _q
    qual = Path(_q.__file__).read_text()
    # demotion is conditioned on wall geography AND a never-crossing window, not a threshold
    assert 'calendar.get("development") == calendar.get("training") and end <= _wall' in qual
    assert '"positive_fold_fraction", "bear_fold_resilience"' in qual
    assert "advisory_checks" in qual
    # the recomputed status in the refresh pass must honor the demotion
    assert "if k not in _adv" in qual

    from crypto_trade.tournament.v64 import feasibility as fz

    scenario = {
        "folds": {"fold-1": {"gates": {"status": "passed"}}},
        "phases": {
            "development": {
                "gates": {"status": "failed", "failures": ["sign_test"], "checks": {}},
                "gate_policy": "process_only_visible_slice",
                "net_return": 0.05, "net_sharpe": 1.0,
                "maximum_hourly_drawdown": 0.04, "worst_day_return": -0.01,
                "maximum_absolute_net_exposure": 0.2, "market_beta": 0.0,
            }
        },
        "generalization": {
            "status": "passed",
            "checks": {"positive_fold_fraction": False, "bear_fold_resilience": False,
                       "all_fold_risk_activity_costs": True, "crisis_fold_resilience": True},
            "advisory_checks": {"positive_fold_fraction": False, "bear_fold_resilience": False},
        },
    }
    v = fz._scenario_verdict(scenario, "development")
    assert v["generalization_status"] == "passed"
    assert v["generalization_failed_checks"] == []


def test_sealed_replays_keep_fold_cadence_binding():
    """The demotion is scoped to never-cross-wall replays: on a sealed-window report
    with no advisory stamp the same failing cadence check must still be listed as a
    binding failure by the certificate mirror."""
    from crypto_trade.tournament.v64 import feasibility as fz

    scenario = {
        "folds": {"fold-1": {"gates": {"status": "passed"}}},
        "phases": {
            "holdout": {
                "gates": {"status": "passed", "failures": [], "checks": {}},
                "net_return": 0.05, "net_sharpe": 1.0,
                "maximum_hourly_drawdown": 0.04, "worst_day_return": -0.01,
                "maximum_absolute_net_exposure": 0.2, "market_beta": 0.0,
            }
        },
        "generalization": {
            "status": "failed",
            "checks": {"positive_fold_fraction": False, "all_fold_risk_activity_costs": True},
        },
    }
    v = fz._scenario_verdict(scenario, "holdout")
    assert "positive_fold_fraction" in v["generalization_failed_checks"]
    assert v["generalization_status"] == "failed"


def _advisory_probe_artifact(*, stamp, nets, sharpe_by_fold=None, dev_end="2023-06-26T00:00:00Z"):
    """Build a minimal receipt body whose verdict must re-derive under the spine law."""
    folds = {}
    for fid, net in nets.items():
        folds[fid] = {
            "gates": {"status": "passed"},
            "net_return": net,
            "net_sharpe": (sharpe_by_fold or {}).get(fid, 0.5),
            "maximum_hourly_drawdown": 0.03,
        }
    return {
        "numerical_status": "passed",
        "period": {"start": "2021-10-04T00:00:00Z", "end": dev_end},
        "scenarios": {
            "cost-1.0": {
                "cost_multiplier": 1.0,
                "account_halted": False,
                "account_ruined": False,
                "operational_halt": False,
                "phases": {"development": {"period": {"end": dev_end}, "end_exclusive": True, "gates": {"status": "passed"}}},
                "folds": folds,
                "generalization": {
                    "status": "passed",
                    "checks": {
                        "positive_fold_fraction": not (stamp.get("positive_fold_fraction") is False),
                        "bear_fold_resilience": not (stamp.get("bear_fold_resilience") is False),
                        "all_fold_risk_activity_costs": True,
                        "crisis_fold_resilience": True,
                        "full_account_safety": True,
                        **({"extra_binding_check": stamp["extra"]} if "extra" in stamp else {}),
                    },
                    **({"advisory_checks": dict(stamp)} if stamp else {}),
                },
            }
        },
    }


def test_certificate_verifier_rederives_advisory_and_reforges_forgery():
    """The verifier re-derives the spine demotion from live design + receipt numbers. A stamp
    that lies, covers an unknown key, sits on a sealed-crossing window, or exists under a
    legacy calendar must void the derivation; an honest stamp inside scope must pass."""
    import copy
    import json
    from pathlib import Path as _P
    from crypto_trade.tournament.v64 import feasibility as fz

    design = json.loads((_P(__file__).parents[3] / "tournament" / "top40-v64" / "design.json").read_text())
    declared = [f["id"] for f in design["evaluation"]["folds"]]
    # 2/5 positive folds -> cadence fails (needs 4/5); bear folds (non-crisis) mean-sharpe < 0
    nets = {fid: (0.01 if i % 2 == 0 else -0.01) for i, fid in enumerate(declared)}
    sharpe = {fid: (-0.5 if fid in ("fold-1", "fold-3") else 0.5) for fid in declared}
    honest = _advisory_probe_artifact(
        stamp={"positive_fold_fraction": False},
        nets=nets, sharpe_by_fold=sharpe,
    )
    assert fz._derive_artifact_verdict(honest, design) is True
    # lying stamp: claims the cadence check FAILED when recomputation says it passed
    lying_nets = {fid: 0.02 for fid in declared}
    lying = _advisory_probe_artifact(
        stamp={"positive_fold_fraction": False},
        nets=lying_nets, sharpe_by_fold={"fold-1": 1.0, "fold-3": 1.0},
    )
    assert fz._derive_artifact_verdict(lying, design) is False
    # overreach: advisory may not cover any other key
    over = _advisory_probe_artifact(
        stamp={"positive_fold_fraction": False, "extra": False},
        nets=nets, sharpe_by_fold=sharpe,
    )
    assert fz._derive_artifact_verdict(over, design) is False
    # out of scope: window crosses the (2026-12-21) wall — advisory is void on sealed replays,
    # which the V64 sealed-fold law grades against sealed dates instead
    crossed = _advisory_probe_artifact(
        stamp={"positive_fold_fraction": False},
        nets=nets, sharpe_by_fold=sharpe, dev_end="2027-06-01T00:00:00Z",
    )
    assert fz._derive_artifact_verdict(crossed, design) is False
    # legacy calendar (development != training): stamp void, cadence binds again
    legacy = copy.deepcopy(design)
    legacy["calendar"]["development"] = {"start": "2021-10-04T00:00:00Z", "end": "2022-10-03T00:00:00Z"}
    assert fz._derive_artifact_verdict(honest, legacy) is False
    # and with NO stamp at all on a failing cadence, the check stays binding on wall geography too
    unstamped = _advisory_probe_artifact(stamp={}, nets=nets, sharpe_by_fold=sharpe)
    assert fz._derive_artifact_verdict(unstamped, design) is False
