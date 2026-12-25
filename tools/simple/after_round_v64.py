"""Measure the lane a team leaves behind, and write rich V64 feedback for the next round.

V64 feedback law (pass-1 leakage seal):
1. Structural admission checks (source review, <= 5 tunable parameter cap, assigned strategy family).
2. Walk-forward regime feedback (crash / rally / chop verdicts, beta-adjusted alpha, repair hint)
   computed strictly over the TRAINING tape up to ``calendar.training.end`` (fail-closed). The
   development ladder is organizer-side: the lane receives the verdict bit and the NAMES of failed
   gates — never development values, dates, window stamps, or basket returns.
3. Training folds are fully transparent (A6/P1): every fold leg at 1x and 2x, gate failures,
   synthetic training-built stress curves, and round-over-round training risk deltas.
   Development, holdout and catch-up stay sealed until the reveal.

    python tools/simple/after_round_v64.py --release <release> --stage <stage> --team <team> --round N
"""

from __future__ import annotations

import argparse
import json
import os
import re as _re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from measure_v64 import measure, summarise  # noqa: E402


def news(stage, *, templates=None):
    """The lane files a team left behind, or the reason there is nothing to measure."""
    lane = Path(stage) / "lane"
    source, configuration = lane / "strategy.py", lane / "configuration.json"
    fallback = False
    if not source.is_file() or not configuration.is_file():
        if templates is None:
            return None, (
                "the lane has no strategy.py"
                if not source.is_file()
                else "the lane has no configuration.json"
            )
        source, configuration, fallback = (
            Path(templates) / "strategy.py",
            Path(templates) / "configuration.json",
            True,
        )
        if not source.is_file() or not configuration.is_file():
            return None, "the lane is empty and the kit template is unavailable"
    return (
        dict(stage=stage, lane=lane, source=source, configuration=configuration, fallback=fallback),
        None,
    )


def structural_admission(release_path: Path, team: str, source: Path, configuration_path: Path) -> dict:
    """Enforce V64 structural admission: parameter budget, assigned family, and AST source review."""
    from crypto_trade.tournament.v9.platform import validate_configuration
    from crypto_trade.tournament.v9.source_review import SourceReviewError
    from crypto_trade.tournament.v9.source_review import review as source_review
    from crypto_trade.tournament.v64 import anti_overfit, templates
    from crypto_trade.tournament.v64.release import load_release

    release = load_release(release_path)
    design = release.design
    failures: list[str] = []

    try:
        configuration = json.loads(configuration_path.read_text())
        configuration = json.loads(json.dumps(validate_configuration(configuration), allow_nan=False))
    except Exception as exc:
        return dict(passed=False, failures=[f"invalid configuration.json: {exc}"], tunable_params=None, family=None)

    budget = anti_overfit.OverfitBudget(**design["generalization"]["overfit_budget"])
    param_check = anti_overfit.check_parameter_budget(configuration, budget)
    if not param_check["passed"]:
        failures.append(f"parameter_budget: {param_check['reason']}")

    teams = [a["team"] for a in design["roster"]["assignments"]]
    assignment = templates.assign_families(teams)
    family_check = templates.check_family_declaration(team, configuration.get("family"), assignment)
    if not family_check["passed"]:
        failures.append("family_declaration: " + "; ".join(family_check["failures"]))

    try:
        exposed = frozenset(
            release.store.exposed_symbols(
                pd.Timestamp(design["calendar"]["training"]["end"]) - pd.Timedelta(hours=1)
            )
        )
        # Collapse guard for the wall anchor. The denominator must be the NEARBY live tape, not
        # the whole 2021-2026 generation: a wall at 2023-06 legitimately sees far fewer listings
        # than the store has ever carried (collapsed coins delist). A wrong anchor (generation
        # start, far future, pre-history) instead collapses versus six months earlier.
        _nearby = frozenset(
            release.store.exposed_symbols(
                pd.Timestamp(design["calendar"]["training"]["end"]) - pd.Timedelta(days=180)
            )
        )
        if len(exposed) < 20 or len(exposed) * 5 < len(_nearby) * 3:
            raise RuntimeError(
                f"AST-review universe collapsed at the wall anchor: {len(exposed)} exposed vs "
                f"{len(_nearby)} live six months earlier ({len(release.store.symbols)} ever listed)"
            )
        findings = source_review(
            source.read_text(), sdk_package=release.worker.sdk_package, asset_names=exposed
        )
        findings += source_review("PARAMETERS = " + repr(configuration), asset_names=exposed)
        if findings:
            detail = "; ".join(str(f)[:160] for f in findings[:6])
            failures.append(f"source_review: {detail}")
    except SourceReviewError as exc:
        failures.append(f"source_review: {exc}")

    return dict(
        passed=not failures,
        failures=failures,
        tunable_params=param_check["tunable_params"],
        max_tunable_params=param_check["max_tunable_params"],
        assigned_family=family_check["assigned"],
        declared_family=family_check["declared"],
    )


# (V64-A6) fence_research_only is DELETED with the hidden sealed layer: team-facing summaries now
# report the complete, predeclared fold set; robustness selection is the transparent minimax.


def compute_walk_forward(release_path: Path, report_dir: Path, report: dict, family=None) -> dict | None:
    """Compute fail-closed V64 walk-forward regime feedback strictly through training.end."""
    from crypto_trade.tournament.v64 import walkforward
    from crypto_trade.tournament.v64.regime_evaluation import (
        basket_daily_equity,
        classify_from_design,
        rally_participation_exempt,
        risk_budget_from_design,
    )
    from crypto_trade.tournament.v64.release import load_release

    release = load_release(release_path)
    design = release.design
    if not design.get("regimes"):
        return None
    daily_path = report_dir / "cost-1.0" / "daily_returns.csv.gz"
    if not daily_path.is_file():
        daily_path = report_dir / "cost-1.0" / "daily_returns.csv"
    if not daily_path.is_file():
        return None

    frame = pd.read_csv(daily_path)
    daily = frame.set_index(pd.to_datetime(frame["day"], utc=True))["return"]
    book_equity = (1.0 + daily).cumprod()

    # V64 pass-1 leakage seal (reviewer F1): walk-forward rides the TRAINING tape only. The old
    # bound ran to development.end, handing every lane the sealed window's regime composition,
    # basket returns and end date — the exact fit-to-sealed-tape channel the prior-edition reflection
    # named (development Sharpe drifting upward round over round, with most holdout books
    # flipping sign against their development trend).
    visible_end = pd.Timestamp(design["calendar"]["training"]["end"])
    # V64 wall geography: the sealed set is phase-dependent. When development is declared as
    # the visible slice itself (development == training) it is NOT sealed and the fence is the
    # wall; a legacy post-wall development window joins the sealed set via its start.
    _cal = design["calendar"]
    _sealed_starts = [pd.Timestamp(_cal[name]["start"]) for name in ("holdout", "catchup")]
    _dev_start = pd.Timestamp(_cal["development"]["start"])
    if _dev_start >= visible_end:
        _sealed_starts.append(_dev_start)
    assert visible_end <= min(_sealed_starts), (
        "feedback boundary must not cross into any sealed window"
    )
    origin = pd.Timestamp(design["evaluation"]["folds"][0]["start"])

    basket = basket_daily_equity(release.store)
    basket = basket.loc[(basket.index >= origin) & (basket.index < visible_end)]
    book = book_equity.loc[(book_equity.index >= origin) & (book_equity.index < visible_end)]
    if len(basket) < 2 or len(book) < 2:
        return None
    basket = basket / basket.iloc[0]
    book = book / book.iloc[0]

    budget = risk_budget_from_design(design)
    windows = classify_from_design(basket, design)
    fp = ((report.get("scenarios") or {}).get("cost-1.0") or {}).get("full_path") or {}
    net_exposure = float(fp.get("maximum_absolute_net_exposure") or 0.0)
    declared_net_ratio = float(fp.get("maximum_declared_net_exposure") or 0.0)
    feedback = walkforward.walk_forward_feedback(
        book,
        basket,
        windows,
        budget,
        visible_end=visible_end,
        net_exposure=net_exposure,
        declared_net_ratio=declared_net_ratio,
        # A2 law (reviewer pass-1 Q4): exempt sleeves must not be shown a rally FAIL that the
        # frozen tier law waives — feedback must match the grader, not the old blanket mandate.
        rally_exempt=rally_participation_exempt(design, family),
    )
    # Double-check fail-closed boundary on every returned window.
    for w in feedback.get("windows") or []:
        if pd.Timestamp(w["end"]) > visible_end:
            raise AssertionError("walk-forward feedback leaked a window past development.end")
    # V64-A6 transparent fold law: there is NO hidden fold layer any more. The former sealed-layer
    # fence was label-level theatre over bars every strategy already sees inside the mounted
    # training tape (addendum F4.2); the honest law discloses every window and scores the minimax
    # across all of them (see fold_layers v2). Nothing is withheld from this point.
    feedback["fold_law"] = "transparent_minimax_all_folds"
    return json.loads(json.dumps(feedback, allow_nan=False, default=str))


def compute_diagnostics(report_dir: Path, report: dict, *, research_ids: set[str] | None = None) -> dict:
    """Extract extra actionable diagnostics (beta, net, breadth, stop share) for feedback.md.

    P1: when research_ids is given, fold diagnostics cover only the team-visible research layer;
    sealed qualification folds are never summarized into team feedback."""
    diag: dict = {}
    scenario = (report.get("scenarios") or {}).get("cost-1.0") or {}
    full = scenario.get("full_path") or {}
    dev = (scenario.get("phases") or {}).get("development") or {}
    for key in (
        "market_beta",
        "maximum_absolute_net_exposure",
        "maximum_declared_net_exposure",
        "minimum_effective_breadth",
        "mean_effective_breadth",
        "invalid_decision_share",
    ):
        if key in full:
            diag[key] = full.get(key)
    folds_1x = scenario.get("folds") or {}
    crisis_ids = [fid for fid in ("fold-1", "fold-2", "fold-3")
                  if research_ids is None or fid in research_ids]
    bear_rows = [folds_1x[fid] for fid in crisis_ids if fid in folds_1x]
    if bear_rows:
        bear_sh = [float(b["net_sharpe"]) for b in bear_rows if b.get("net_sharpe") is not None]
        diag["bear_fold_mean_sharpe"] = float(sum(bear_sh) / len(bear_sh)) if bear_sh else None
        diag["bear_fold_max_drawdown"] = float(max(b.get("maximum_hourly_drawdown", 0.0) for b in bear_rows))
    diag["development_market_beta"] = dev.get("market_beta")
    diag["development_net_return"] = dev.get("net_return")
    diag["development_drawdown"] = dev.get("maximum_hourly_drawdown")
    # V64-B2: own-decision rank-IC diagnostic (weights vs next-week cross-sectional returns).
    ric = scenario.get("rank_ic")
    if isinstance(ric, dict) and ric.get("weeks"):
        diag["rank_ic"] = ric

    fills_path = report_dir / "cost-1.0" / "fills.csv.gz"
    if not fills_path.is_file():
        fills_path = report_dir / "cost-1.0" / "fills.csv"
    if fills_path.is_file():
        try:
            fills = pd.read_csv(fills_path)
            if len(fills):
                stop = fills["reason"] == "stop"
                diag["fills_total"] = int(len(fills))
                diag["stop_exits"] = int(stop.sum())
                diag["stop_share"] = float(stop.mean())
        except Exception:
            pass
    return diag


def _failed_check_margins(payload: dict, failures: list[str]) -> list[str]:
    """Quote the engine's own numbers with a margin for every failed generalization check."""
    views = payload.get("views") or {}
    names = {str(f).split(":")[-1].strip() for f in failures}
    lines: list[str] = []
    for view_name in ("cost-1.0", "cost-2.0"):
        view = views.get(view_name)
        if not isinstance(view, dict):
            continue
        dev = view.get("development") or {}
        folds = view.get("folds") or {}
        bits: list[str] = []
        if "development" in names and dev.get("net_sharpe") is not None:
            bits.append(
                f"development net Sharpe {float(dev['net_sharpe']):+.3f} vs required >= 0.50 "
                f"(gap {float(dev['net_sharpe']) - 0.50:+.3f})"
            )
        if "positive_fold_fraction" in names and folds.get("count"):
            bits.append(
                f"positive training folds {folds.get('positive')}/{folds.get('count')} vs required >= 5/8"
            )
        if "all_fold_risk_activity_costs" in names:
            rows = folds.get("rows") or []
            neg = [str(r.get("fold")) for r in rows if (r.get("net_return") or 0) <= 0]
            bits.append(
                "folds failing their own risk/activity/cost gates"
                + (f": {', '.join(neg)}" if neg else " (see fold table)")
            )
        if "carried_account_drawdown" in names and view.get("account_drawdown") is not None:
            bits.append(
                f"carried account drawdown {float(view['account_drawdown'])*100:.2f}% vs 15% governor"
            )
        if "bear_fold_resilience" in names:
            bits.append(
                "bear folds 1-3 require max hourly DD <= 10% each and mean net Sharpe >= 0.0 "
                "(check the fold table above; the bear folds are the deepest drawdown ones)"
            )
        if "full_account_safety" in names and view.get("maximum_hourly_drawdown") is not None:
            bits.append(
                f"full-path max hourly DD {float(view['maximum_hourly_drawdown'])*100:.2f}%, "
                f"worst day {float(view.get('worst_day_return') or 0)*100:.2f}%, "
                f"underwater {view.get('maximum_underwater_hours')} h, "
                f"turnover {view.get('annualized_one_way_turnover')}, "
                f"fill cost {float(view.get('annualized_fill_cost_fraction') or 0)*100:.2f}%/yr"
            )
        if "complete_account_survived" in names:
            bits.append("the account reached a halted/ruined operational state before the window end")
        for b in bits:
            lines.append(f"- [{view_name}] {b}")
    return lines


def compute_synthetic_crises(
    release_path: Path,
    lane_dir: Path,
    training_mount: Path | None = None,
    *,
    scenarios: list[str] | None = None,
    severities: list[float] | None = None,
    draw: int | None = None,
) -> dict | None:
    """Run the synthetic unseen-regime crisis suite strictly against the clipped training mount.

    V64: the organizer passes a per-team-per-round `draw` (victims/anchors re-roll inside the
    scenarios) so a fixed published tape can never be optimized into a checkbox by round 3;
    `severities` requests the degradation ladder (binary verdicts saturate — the slope is the
    signal). Feedback still ships aggregate verdicts only, never the draw itself.
    """
    from crypto_trade.tournament.v64.release import load_release

    release = load_release(release_path)
    kit_dir = Path(release.artifacts["kit"]["path"]).resolve().parent
    lab_script = kit_dir / "stress_lab.py"
    if not lab_script.is_file():
        return None
    t_root = training_mount
    if t_root is None:
        stage_train = Path.home() / ".top40v64-stage" / "training"
        cands = sorted(stage_train.glob("is-*"))
        t_root = cands[0] if cands else None
    if t_root is None or not Path(t_root).is_dir():
        return None

    with tempfile.TemporaryDirectory(prefix="v64-crisis-") as tmp:
        out_json = Path(tmp) / "crisis.json"
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
            "VECLIB_MAXIMUM_THREADS": "1",
            "PYTHONPATH": str(kit_dir),
            "T14_TRAINING_DATA": str(Path(t_root).resolve()),
        }
        cmd = [
            sys.executable,
            str(lab_script),
            str(Path(lane_dir).resolve()),
            "--training",
            str(Path(t_root).resolve()),
            "--crisis-only",
            "--json",
            str(out_json),
        ]
        for scen in scenarios or ():
            cmd += ["--scenario", scen]
        for sv in severities or ():
            cmd += ["--severity", str(float(sv))]
        if draw is not None:
            cmd += ["--draw", str(int(draw))]
        n_scen = len(scenarios) if scenarios else 19
        n_rung = max(1, len(severities or ()))
        # +8 sims: P6 rally suite runs at the two default ladder rungs, 1x and 2x costs.
        budget = max(600, 130 * (n_scen * n_rung + 8))
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                timeout=budget,
                check=False,
            )
            if out_json.is_file():
                return json.loads(out_json.read_text())
            return dict(error=f"stress_lab failed (rc={proc.returncode}); details withheld from the lane")
        except Exception as exc:
            return dict(error=f"stress_lab exception: {type(exc).__name__}: {exc}")


def compute_plateau(
    release_path: Path,
    lane_dir: Path,
    training_mount: Path | None = None,
) -> dict | None:
    # V64 spine: the +-20% parameter-neighborhood plateau is BINDING, organizer-replayed.
    # Mirrors the stress_lab invocation pattern of compute_synthetic_crises but runs the
    # plateau-only mode (1 base + 2 sims per numeric parameter at 2x costs). A brittle book
    # (any neighbor losing more than the lab's relative drop budget from a healthy base) fails
    # structural admission; an unrunnable audit fails tight, like every other obligation.
    from crypto_trade.tournament.v64.release import load_release

    release = load_release(release_path)
    kit_dir = Path(release.artifacts["kit"]["path"]).resolve().parent
    lab_script = kit_dir / "stress_lab.py"
    if not lab_script.is_file():
        return None
    t_root = training_mount
    if t_root is None:
        stage_train = Path.home() / ".top40v64-stage" / "training"
        cands = sorted(stage_train.glob("is-*"))
        t_root = cands[0] if cands else None
    if t_root is None or not Path(t_root).is_dir():
        return None
    with tempfile.TemporaryDirectory(prefix="v64-plateau-") as tmp:
        out_json = Path(tmp) / "plateau.json"
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
            "VECLIB_MAXIMUM_THREADS": "1",
            "PYTHONPATH": str(kit_dir),
            "T14_TRAINING_DATA": str(Path(t_root).resolve()),
        }
        cmd = [
            sys.executable,
            str(lab_script),
            str(Path(lane_dir).resolve()),
            "--training",
            str(Path(t_root).resolve()),
            "--plateau-only",
            "--json",
            str(out_json),
        ]
        n_params = max(1, len(_numeric_param_paths_for_budget(lane_dir)))
        budget = max(600, 240 * (2 * n_params + 1))
        try:
            proc = subprocess.run(
                cmd, env=env, capture_output=True, text=True, timeout=budget, check=False
            )
            if out_json.is_file():
                return json.loads(out_json.read_text())
            return dict(error=f"plateau audit failed (rc={proc.returncode})")
        except Exception as exc:
            return dict(error=f"plateau audit exception: {type(exc).__name__}: {exc}")


def compute_selftest(
    release_path: Path,
    lane_dir: Path,
    training_mount: Path | None = None,
) -> dict | None:
    # V64 wall law: organizer replay of the lane's declared SPLIT/SELF_TEST artifacts with the
    # kit engine. Same invocation shape as compute_plateau; a lane without the artifacts fails
    # the replay with an explicit error, which the grading gate treats as a violation.
    from crypto_trade.tournament.v64.release import load_release

    release = load_release(release_path)
    kit_dir = Path(release.artifacts["kit"]["path"]).resolve().parent
    lab_script = kit_dir / "stress_lab.py"
    if not lab_script.is_file():
        return None
    t_root = training_mount
    if t_root is None:
        stage_train = Path.home() / ".top40v64-stage" / "training"
        cands = sorted(stage_train.glob("is-*"))
        t_root = cands[0] if cands else None
    if t_root is None or not Path(t_root).is_dir():
        return None
    with tempfile.TemporaryDirectory(prefix="v64-selftest-") as tmp:
        out_json = Path(tmp) / "selftest.json"
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
            "VECLIB_MAXIMUM_THREADS": "1",
            "PYTHONPATH": str(kit_dir),
            "T14_TRAINING_DATA": str(Path(t_root).resolve()),
        }
        cmd = [
            sys.executable,
            str(lab_script),
            str(Path(lane_dir).resolve()),
            "--training",
            str(Path(t_root).resolve()),
            "--selftest",
            "--json",
            str(out_json),
        ]
        try:
            proc = subprocess.run(
                cmd, env=env, capture_output=True, text=True, timeout=1800, check=False
            )
            if out_json.is_file():
                return json.loads(out_json.read_text())
            return dict(error=f"selftest replay failed (rc={proc.returncode})")
        except Exception as exc:
            return dict(error=f"selftest replay exception: {type(exc).__name__}: {exc}")


def _numeric_param_paths_for_budget(lane_dir: Path) -> list[str]:
    # Cheap param census so the plateau timeout budget scales with the book.
    cfg = Path(lane_dir) / "configuration.json"
    try:
        raw = json.loads(cfg.read_text())
    except Exception:
        return ["?"]

    def walk(node, prefix=""):
        found: list[str] = []
        if isinstance(node, dict):
            for k, v in node.items():
                found += walk(v, f"{prefix}.{k}" if prefix else str(k))
        elif isinstance(node, (list, tuple)):
            for i, v in enumerate(node):
                found += walk(v, f"{prefix}.{i}")
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            found.append(prefix)
        return found

    return walk(raw) or ["?"]


def repeated_book(stage, identity):
    """The identity of the previous round's book, when this round resubmitted it unchanged."""
    previous = Path(stage) / "lane" / "previous-round" / "feedback.json"
    if not previous.is_file() or not identity:
        return None
    try:
        record = json.loads(previous.read_text())
    except Exception:
        return None
    if record.get("identity") != identity:
        return None
    try:
        return int(record.get("round"))
    except (TypeError, ValueError):
        return None


_LEAK_PROSE = __import__("re").compile(
    r"\bV(?!64\b\b)\d{2}\b|\bv(?!64\b\b)\d{2}\b"
    "|bur" + "ned|post" + "-mortem|REFLEC" + "TION|zero q" + "ualified|survi" + "vors"
)
_LEAK_TEAM = __import__("re").compile(r"\b[Tt]eam[- _]?\d{1,3}\b")
# organizer filesystem knowledge never belongs in a lane payload (pass-4 F9)
_LEAK_PATH = __import__("re").compile(
    r"/home/roberto|/mnt/[a-z]/|\.top40v64-stage|crypto-trade-data|calibration-[0-9a-f]{12}"
    r"|private/kit|release/[0-9a-f]{64}|state/top40v64/|top40-v64/private/"
)


_HOST_PATH = __import__("re").compile(r"/(?:home|mnt)/[^\s\"'\]]+")
_STAGE_DIR = __import__("re").compile(r"\.top40v\d{2}-stage(?:/[^\s\"'\]]*)?")
_LEAK_TEAM_CAPS = __import__("re").compile(r"\bTEAM[- _]\d{1,3}\b")


def _host_neutral(obj):
    """pass-5 F1: organizer-side stress reports embed resolved HOST paths (lane=str(resolve())).
    Participant-visible payloads must carry the lane NAME, never the host filesystem. Neutralize
    at the producer; the _LEAK_PATH guard below stays as the second layer."""
    if isinstance(obj, str):
        obj = _STAGE_DIR.sub("stage", obj)
        return _HOST_PATH.sub(lambda m: "/" + m.group(0).rstrip("/").rsplit("/", 1)[-1], obj)
    if isinstance(obj, list):
        return [_host_neutral(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _host_neutral(v) for k, v in obj.items()}
    return obj


# ---------------------------------------------------------------- pass-1 leakage seal (F1/F2)
_ISO_DATE = __import__("re").compile(r"\d{4}-\d{2}-\d{2}")
_DEV_METRIC_KEY = __import__("re").compile(
    r'"(?:development|development_market_beta|development_net_return|development_drawdown'
    r'|daily_returns|views|full_path|rank_ic)"\s*:'
)
# Set by configure_seal_bounds() from the frozen design; None keeps the date rule dormant (tests).
_SEAL_BOUNDS: dict = {}


def configure_seal_bounds(design: dict):
    """Pin the guard's sealed-span fence to the frozen calendar before any lane write."""
    _SEAL_BOUNDS["training_end"] = str(design["calendar"]["training"]["end"])[:10]
    # Pass-2 row-allowlist: fold rows are keyed by the design's declared fold ids; anything
    # else riding the rows array (a synthetic "fold-ladder" row) is a smuggling channel.
    _SEAL_BOUNDS["fold_ids"] = {
        str(f.get("id")) for f in (design.get("evaluation") or {}).get("folds") or []
        if f.get("id")
    }


def _gate_names(tokens):
    """Development-ladder failures reduced to their GATE NAMES.

    Pass-1 decision (feedback law): a lane may learn WHICH gates bind it (an earlier-edition
    lesson: silence about failure causes breeds wasted rounds) but never sealed-span values,
    fractions, dates or window stamps (a later lesson: exact dev numbers became a fit-to-tape
    conformance channel).
    """
    out = set()
    for token in tokens or []:
        head = str(token).split("@", 1)[0]
        m = _re.match(r"[A-Za-z][A-Za-z0-9_:]*", head)
        name = (m.group(0) if m else "gate_failure").rstrip(":")
        # Names are colon-hierarchies (scorecard:risk:net_ratio_ceiling); details are numeric
        # tails (sign_test:2/4<0.60). Keep leading alphabetic segments, drop digit-bearing ones —
        # the fraction itself is a sealed-span measurement and never travels to the lane.
        segments = [s for s in name.split(":") if not any(ch.isdigit() for ch in s)]
        name = ":".join(segments) or "gate_failure"
        if name == "sign_test":
            name = "block_sign_reliability"
        elif name == "development":
            name = "development_ladder_gate"
        out.add(name)
    return sorted(out) or ["gate_failure"]


def _fold_col(rows, key, fn):
    vals = [float(r[key]) for r in rows or []
            if isinstance(r, dict) and r.get(key) is not None]
    return fn(vals) if vals else None


def _sanitize_visible_text(value, own=None):
    """Pass-2 F3/F4: free text the grader authors (structural repair failures quoting source
    files, refusal messages) may carry ISO dates, epoch timestamps, or identifiers that the
    numeric tripwires cannot see. Sanitize at the choke point: redact date-shaped and epoch-like
    number runs and foreign team ids, hard-cap length."""
    text = str(value)[:240]
    text = _re.sub(r"/(?:home|mnt/[a-zA-Z])/[^\s\"']*", "[path]", text)  # host paths
    if _ISO_DATE is not None:
        text = _ISO_DATE.sub("[date]", text)
    text = _re.sub(r"\b1\d{9}(?:\.\d+)?\b", "[ts]", text)  # 10-digit epoch seconds
    text = _re.sub(r"\b1\d{12}\b", "[ts]", text)  # 13-digit epoch millis
    if own is not None:
        text = _re.sub(r"\bteam-\d+\b", lambda m: m.group(0) if m.group(0) == own else "[team]", text)
    return text


def publish_feedback_safe(stage, team, number, summary, **kwargs):
    """Pass-2 seal law: a guard trip must never ABORT a real round's feedback — the team still
    gets its verdict bit and gate names. If the sealed payload trips a tripwire, fall back to a
    content-free structural_failed record; the full event is left on the organizer side."""
    try:
        return write_feedback(stage, team, number, summary, **kwargs)
    except AssertionError as exc:  # noqa: PERF203
        minimal = dict(
            identity=(summary or {}).get("identity"),
            invalid_reason=None,
            numerical_status="structural_failed",
            period=None,
            full_path={},
            development={},
            folds={},
            views={},
            failures=["feedback_seal_refusal_contact_organizer"],
        )
        for key in ("structural", "walk_forward", "synthetic_crises"):
            kwargs.pop(key, None)
        kwargs["diagnostics"] = {}
        print(f"SEAL_REFUSAL_FALLBACK team={team} round={number}: {exc}", file=sys.stderr)
        return write_feedback(stage, team, number, minimal, **kwargs)


def seal_structural_for_lane(structural, own=None):
    """Lane view of structural admission: the verdict bit + sanitized repair hints only."""
    if not isinstance(structural, dict):
        return None
    failures = structural.get("failures") or []
    return {
        "passed": bool(structural.get("passed")),
        "failures": [_sanitize_visible_text(f, own=own) for f in list(failures)[:12]],
    }


def seal_for_lane(summary: dict) -> dict:
    """Strip every development-span value from the lane summary; keep training-transparency.

    The organizer keeps the full report beside it (v64_meta.json, release side, never mounted);
    this is the ONLY view the lane receives. Development influence survives as the numerical
    verdict bit and sanitized failed-gate names.
    """
    s = dict(summary)
    views = s.pop("views", None) or {}
    s.pop("development", None)
    s.pop("full_path", None)
    s.pop("period", None)
    s.pop("daily_returns", None)
    fold_ids = _SEAL_BOUNDS.get("fold_ids")
    def _legal_rows(rows):
        out = [r for r in rows if isinstance(r, dict) and r.get("net_return") is not None]
        if fold_ids:
            out = [r for r in out if str(r.get("fold")) in fold_ids]
        return out
    rows_1x = _legal_rows((s.get("folds") or {}).get("rows") or [])
    rows_2x = _legal_rows(((views.get("cost-2.0") or {}).get("folds") or {}).get("rows") or [])
    # REBUILT, not merged: stale aggregate keys (fractions computed pre-filter) cannot survive.
    s["folds"] = {"rows": rows_1x, "rows_2x": rows_2x}
    both = rows_1x + rows_2x
    sh1 = sorted(float(r["net_sharpe"]) for r in rows_1x if r.get("net_sharpe") is not None)
    s["training_summary"] = {
        "folds_total": len(rows_1x),
        "folds_positive_1x": sum(1 for r in rows_1x if (r.get("net_return") or 0.0) > 0.0),
        "folds_positive_2x": sum(1 for r in rows_2x if (r.get("net_return") or 0.0) > 0.0),
        "worst_fold_sharpe_1x": _fold_col(rows_1x, "net_sharpe", min),
        "worst_fold_sharpe_2x": _fold_col(rows_2x, "net_sharpe", min),
        "median_fold_sharpe_1x": sh1[len(sh1) // 2] if sh1 else None,
        "max_fold_daily_dd_pct": _fold_col(both, "maximum_daily_drawdown", max),
        "max_fold_abs_beta": _fold_col(
            both, "market_beta", lambda v: max(abs(x) for x in v)) if both else None,
        "min_fold_breadth": _fold_col(both, "minimum_effective_breadth", min),
        "worst_fold_day": _fold_col(both, "worst_day_return", min),
        "mean_fold_annualized_vol": _fold_col(both, "annualized_volatility_fraction",
                                              lambda v: sum(v) / len(v)),
        "max_fold_annualized_turnover": _fold_col(both, "annualized_one_way_turnover", max),
    }
    s["failures"] = _gate_names(summary.get("failures"))
    s["feedback_law"] = "v64_training_transparent_dev_sealed_gate_names"
    return s


def seal_diagnostics_for_lane(diag: dict) -> dict:
    d = dict(diag or {})
    for key in ("development_market_beta", "development_net_return", "development_drawdown",
                "rank_ic", "market_beta", "maximum_absolute_net_exposure",
                "maximum_declared_net_exposure", "minimum_effective_breadth",
                "mean_effective_breadth", "invalid_decision_share", "stop_share",
                "stop_exits", "fills_total",
                # Pass-2 F6: the per-row ledger can be keyed by arbitrary (even injected) names
                # and carries sealed-span columns; the training_summary above already gives the
                # team everything lawful to act on.
                "rows"):
        d.pop(key, None)
    # bear_fold_* diagnostics are TRAINING fold rows (fold-1..3 inside the mounted tape): keep.
    return d


def _guard_no_leak(text, where, own=None):
    """Pass-2 HIGH-3 (pass-3 corrected): scan the COMPLETE composed participant-visible payload
    at the write site. The lane's OWN team id legitimately appears in its own feedback and in
    structural repair failures; FOREIGN team ids are the cross-lane leak. Prior-edition prose is
    blocked unconditionally."""
    hit = _LEAK_PROSE.search(str(text))
    if hit:
        raise AssertionError(f"participant-visible leak blocked at {where}: {hit.group(0)!r}")
    # V64 pass-1 (reviewer F2): the old tripwire could not SEE the sealed-span class of leak at
    # all — dev metrics rode into the lane as ordinary numbers. Fence tape dates past training.end
    # and any development metric block, measured_at wall-clock stamps excepted.
    body = str(text)
    key_hit = _DEV_METRIC_KEY.search(body)
    if key_hit:
        raise AssertionError(f"sealed-phase metric blocked at {where}: {key_hit.group(0)!r}")
    bound = _SEAL_BOUNDS.get("training_end")
    if bound:
        allowed = _SEAL_BOUNDS.get("allowed_dates") or set()
        for m in _ISO_DATE.finditer(body):
            if m.group(0) > bound and m.group(0) not in allowed:
                raise AssertionError(f"sealed-span date blocked at {where}: {m.group(0)!r}")
    path_hit = _LEAK_PATH.search(str(text))
    if path_hit:
        raise AssertionError(f"organizer path leak blocked at {where}: {path_hit.group(0)!r}")
    own_str = str(own) if own else None
    for m in list(_LEAK_TEAM.finditer(str(text))) + list(_LEAK_TEAM_CAPS.finditer(str(text))):
        if own_str is None or m.group(0) != own_str:
            raise AssertionError(f"cross-lane team id blocked at {where}: {m.group(0)!r}")


def write_feedback(
    stage,
    team,
    number,
    summary,
    *,
    period,
    measured_at,
    structural=None,
    walk_forward=None,
    diagnostics=None,
    synthetic_crises=None,
    measured_your_files=True,
    name="feedback",
):
    lane = Path(stage) / "lane"
    # Pass-1 leakage seal: the lane view is the TRAINING projection + gate names. Everything the
    # summary carried about the sealed development span is stripped at this single choke point.
    summary = seal_for_lane(summary)
    diagnostics = seal_diagnostics_for_lane(diagnostics or {})
    structural = seal_structural_for_lane(structural, own=team) if structural else None
    payload = {key: value for key, value in summary.items() if key != "period"}
    payload.update(
        schema="top40-v64-simple-feedback-v2",
        team=team,
        round=number,
        measured_at=measured_at,
        period=None,
        structural=structural,
        walk_forward=walk_forward,
        diagnostics=diagnostics or {},
        synthetic_crises=synthetic_crises,
        interpretation=(
            "Measured by the host from the files you left in the lane at the end of the round. "
            "This is the same engine and the same gates as every other measurement; nothing in "
            "this record is a self-reported number. V64 wall law: organizer feedback exists only "
            "strictly before the published wall, and the visible slice IS your development span — "
            "every number you see here is pre-wall. Beyond the wall there is a long sealed gate "
            "and a catch-up tape; neither will be measured, ranked, or disclosed to you before "
            "the reveal. Generalizing past the wall is your responsibility, not the organizer's: "
            "pre-register your own out-of-sample discipline in the lane (SPLIT.json + "
            "SELF_TEST.json) — the organizer replays it with the kit engine and grades the "
            "integrity delta every round."
        ),
        measured_your_files=measured_your_files,
    )
    _SEAL_BOUNDS["allowed_dates"] = {str(measured_at)[:10]}
    repeated = repeated_book(stage, payload.get("identity"))
    if repeated is not None:
        payload["repeated_round"] = repeated
    prev_fb_path = lane / "previous-round" / "feedback.json"
    if prev_fb_path.is_file():
        try:
            prev_fb = json.loads(prev_fb_path.read_text())
            prev_ts = prev_fb.get("training_summary") or {}
            cur_ts = payload.get("training_summary") or {}
            prev_diag = prev_fb.get("diagnostics") or {}
            cur_diag = payload.get("diagnostics") or {}
            # Round-over-round discipline rides TRAINING aggregates only (never dev-span vol/DD).
            payload["risk_delta"] = dict(
                prev_round=prev_fb.get("round"),
                prev_worst_fold_sh=prev_ts.get("worst_fold_sharpe_2x"),
                cur_worst_fold_sh=cur_ts.get("worst_fold_sharpe_2x"),
                prev_folds_positive=prev_ts.get("folds_positive_2x"),
                cur_folds_positive=cur_ts.get("folds_positive_2x"),
                prev_mean_fold_vol=prev_ts.get("mean_fold_annualized_vol"),
                cur_mean_fold_vol=cur_ts.get("mean_fold_annualized_vol"),
                prev_max_fold_dd=prev_ts.get("max_fold_daily_dd_pct"),
                cur_max_fold_dd=cur_ts.get("max_fold_daily_dd_pct"),
                prev_bear_sh=prev_diag.get("bear_fold_mean_sharpe"),
                cur_bear_sh=cur_diag.get("bear_fold_mean_sharpe"),
            )
        except Exception:
            pass
    destination = lane / (name + ".json")
    _json_body = json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
    _guard_no_leak(_json_body, name + ".json", own=team)
    _md_body = render(payload)
    _guard_no_leak(_md_body, name + ".md", own=team)
    destination.write_text(_json_body)
    (lane / (name + ".md")).write_text(_md_body)
    return destination, payload


def render(payload):
    """A crisp, actionable V64 verdict: training folds + stresses transparent, ladder sealed."""
    from crypto_trade.tournament.v64 import walkforward

    ts = payload.get("training_summary") or {}
    diag = payload.get("diagnostics") or {}
    structural = payload.get("structural") or {}

    def num(value, scale=1.0, digits=2):
        return "n/a" if value is None else f"{value * scale:.{digits}f}"

    failures = payload.get("failures") or []
    lines = [
        f"# Round {payload['round']} host measurement",
        "",
        f"identity            {str(payload.get('identity') or 'n/a')[:16]}",
        f"numerical_status    {payload.get('numerical_status')}",
        f"failed gates        {', '.join(str(f) for f in failures) or '(none)'}",
        f"structural_passed   {structural.get('passed', 'n/a')} "
        f"(family={structural.get('declared_family')}, "
        f"params={structural.get('tunable_params')}/{structural.get('max_tunable_params')})",
        "",
        "## Development ladder (V64 feedback law: sealed — verdict + gate names only)",
        "",
        "The development window is scored organizer-side with the same gates you can read in "
        "PARTICIPANT-RULES. Iterate on the TRAINING view below; do not fit a sealed tape you "
        "cannot see.",
        "",
        "## Training-fold aggregates (the visible exam)",
        "",
        f"folds positive      {ts.get('folds_positive_1x')}/{ts.get('folds_total')} 1x, "
        f"{ts.get('folds_positive_2x')}/{ts.get('folds_total')} 2x   (needs >= "
        f"{-(-625 * (ts.get('folds_total') or 0) // 1000)}/{ts.get('folds_total')} at both)",
        f"worst fold Sharpe   {num(ts.get('worst_fold_sharpe_1x'))} / 2x "
        f"{num(ts.get('worst_fold_sharpe_2x'))}   (reported; no cross-team dev ranking)",
        f"median fold Sharpe  {num(ts.get('median_fold_sharpe_1x'))}",
        f"max fold daily DD   {num(ts.get('max_fold_daily_dd_pct'), 100.0)}%   (crisis budget 10%)",
        f"max fold |beta|     {num(ts.get('max_fold_abs_beta'))}   (limit <= 0.50)",
        f"min fold breadth    {num(ts.get('min_fold_breadth'), 1.0, 1)}   (floor 13)",
        f"worst fold day      {num(ts.get('worst_fold_day'), 100.0)}%   (limit -4.0%)",
        f"mean fold ann. vol  {num(ts.get('mean_fold_annualized_vol'), 100.0)}%",
        f"max fold turnover   {num(ts.get('max_fold_annualized_turnover'))} 1-way/yr   (limit 104)",
        f"bear folds (fold-1..3, research view) mean Sh {num(diag.get('bear_fold_mean_sharpe'))} "
        f"(>= 0.0), max DD {num(diag.get('bear_fold_max_drawdown'), 100.0)}% (<= 10.0%)",
        "",
    ]

    folds = (payload.get("folds") or {}).get("rows") or []
    folds2 = (payload.get("folds") or {}).get("rows_2x") or []
    folds2_map = {r["fold"]: r for r in folds2}
    if folds:
        lines.append(
            "## Training folds — complete transparent set (V64-A6: every leg shown; the positive-"
            "fold gate binds at the published fraction of all legs — legs are not used to rank teams)"
        )
        lines.append("")
        lines.append("fold     1x_ret    1x_Sh   2x_ret    2x_Sh")
        for row in folds:
            r2 = folds2_map.get(row["fold"]) or {}
            lines.append(
                f"{row['fold']:8} {num(row.get('net_return'), 100.0):>6}%  {num(row.get('net_sharpe')):>6}  "
                f"{num(r2.get('net_return'), 100.0):>6}%  {num(r2.get('net_sharpe')):>6}"
            )
        lines.append("")

    rd = payload.get("risk_delta")
    if isinstance(rd, dict) and rd.get("prev_round") is not None:
        lines += [
            f"## Round-over-round training discipline (Round {rd['prev_round']} -> Round {payload['round']})",
            "",
            f"folds positive 2x   {rd.get('prev_folds_positive')} -> {rd.get('cur_folds_positive')}",
            f"worst fold Sh 2x    {num(rd.get('prev_worst_fold_sh'))} -> {num(rd.get('cur_worst_fold_sh'))}",
            f"mean fold vol       {num(rd.get('prev_mean_fold_vol'), 100.0)}% -> "
            f"{num(rd.get('cur_mean_fold_vol'), 100.0)}%",
            f"max fold DD         {num(rd.get('prev_max_fold_dd'), 100.0)}% -> "
            f"{num(rd.get('cur_max_fold_dd'), 100.0)}%",
            f"bear-fold Sharpe    {num(rd.get('prev_bear_sh'))} -> {num(rd.get('cur_bear_sh'))}",
            "",
        ]

    wf = payload.get("walk_forward")
    if isinstance(wf, dict) and wf.get("regimes"):
        lines.append("## Walk-forward regime feedback (TRAINING tape through training.end ONLY)")
        lines.append("")
        lines.append(walkforward.render_feedback(wf))
        lines.append("")
        lines.append("Per-window detail (research-visible):")
        for w in wf.get("windows") or []:
            tag = "pass" if w.get("passed") else "FAIL(" + ",".join(w.get("failures") or []) + ")"
            lines.append(
                f"  {str(w.get('start'))[:10]}..{str(w.get('end'))[:10]}  {w.get('regime', '?'):5}  "
                f"book {num(w.get('book_return'), 100.0):>6}%  bskt {num(w.get('basket_return'), 100.0):>6}%  "
                f"dd {num(w.get('book_drawdown'), 100.0):>5}%  worstDay {num(w.get('worst_day'), 100.0):>6}%  {tag}"
            )
        lines.append("")

    sc = payload.get("synthetic_crises")
    if isinstance(sc, dict) and sc.get("crises"):
        cs = sc.get("crisis_summary") or {}
        lines += [
            f"## Unseen-Scenario Crisis Resilience ({cs.get('passed', 0)}/{cs.get('total', 0)} PASS, "
            f"{cs.get('warned', 0)} WARN, {cs.get('failed', 0)} FAIL — synthetic training-only stress)",
            "",
            f"{'scenario':28} {'Sh':>6} {'Ret%':>7} {'HrDD%':>6} {'WDay%':>7} {'Halt':>5} {'Verdict':>7}",
        ]
        weak = []
        for sname, sres in sc["crises"].items():
            lines.append(
                f"{sname:28} {num(sres.get('sharpe')):>6} {num(sres.get('net_return'), 100.0):>6}% "
                f"{num(sres.get('max_hourly_dd'), 100.0):>5}% {num(sres.get('worst_day'), 100.0):>6}% "
                f"{str(sres.get('halted')):>5} {str(sres.get('verdict')):>7}"
            )
            if sres.get("verdict") in ("FAIL", "WARN") or (sres.get("sharpe") is not None and sres["sharpe"] < -0.5):
                weak.append(
                    f"{sname}({sres.get('verdict')}, Sh={num(sres.get('sharpe'))}, DD={num(sres.get('max_hourly_dd'), 100.0)}%)"
                )
        if weak:
            lines.append("")
            lines.append(
                "Crisis repair focus for next round (re-test locally with `python /work/kit/stress_lab.py /work/lane --full --plateau`): "
                + "; ".join(weak[:4])
            )
        lines.append("")
        bs_lines = [
            f"- {sname}: positive_fraction={bs.get('positive_fraction')} over {bs.get('blocks')} 13-week blocks"
            for sname, sres in sc["crises"].items()
            if (bs := sres.get("block_sign") or {}).get("positive_fraction") is not None
        ]
        if bs_lines:
            _guard_no_leak("\n".join(lines), "feedback section", own=payload.get("team"))
            lines += [
                "## Block sign on bear-signature tapes (P3 — cadence honesty)",
                "One lucky block cannot carry a cadence of losses; sustained-negative blocks rank poorly even when the tape nets out.",
                *bs_lines,
                "",
            ]
        rc = sc.get("rally_curves") or {}
        rs = sc.get("rally_summary") or {}
        if rc:
            lines += [
                "## Rally participation curves (P6 — the rally half of the frontier)",
                "Final-law floor: every rung with basket_gross >= +30% needs capture_2x >= 0.15 (or declare the sleeve).",
                f"{'rally tape':32} {'rung':>5} {'gross%':>7} {'cap1x':>6} {'cap2x':>6}",
            ]
            for rname, curve in rc.items():
                for rung in sorted(curve, key=float):
                    c = curve[rung]
                    lines.append(
                        f"{rname:32} {rung:>5} {num(c.get('basket_gross'), 100.0):>6}% "
                        f"{num(c.get('capture_1x')):>6} {num(c.get('capture_2x')):>6}"
                    )
            cls = rs.get("classes") or {}
            if cls:
                lines.append(
                    "Class rollup: "
                    + "; ".join(
                        f"{k}={v.get('status')}"
                        + (f" (worst {v.get('worst_capture_2x')})" if v.get("worst_capture_2x") is not None else "")
                        for k, v in cls.items()
                    )
                )
            lines += [
                "Flat-through-rallies books pass the crisis gates but fail the rally participation floor. "
                "Re-test: `python /work/kit/stress_lab.py /work/lane --rally-curve synth_broad_momentum_rally "
                "--rally-curve synth_v_reversal_rebound --rally-curve synth_alt_season_rotation "
                "--rally-curve synth_liquidity_refill_bull --ladder 0.33 --ladder 1.0 --ladder 2.0`",
                "",
            ]
        if sc.get("capacity_curve"):
            cc = sc["capacity_curve"]
            pts = " / ".join(
                f"{h}x-depth Sh={cc[h]['sharpe']}" for h in sorted(cc, key=float, reverse=True)
            )
            lines += [f"Capacity (P4, rank-only): {pts}", ""]
        curve_sum = sc.get("crisis_curves_summary") or {}
        if curve_sum.get("mean_slope") is not None:
            worst_sc = sorted(
                (float(slope), k)
                for k, slope in (curve_sum.get("slopes") or {}).items()
            )[:3]
            lines += [
                f"## Severity ladder (Sharpe slope per severity unit, mean {curve_sum['mean_slope']:+.2f})",
                "Steeper negative slopes lose pre-holdout rank even when the 1.0x rung passes. "
                "Steepest tapes: "
                + "; ".join(f"{k} ({s:+.2f}/unit)" for s, k in worst_sc),
                "",
            ]

    if payload.get("repeated_round") is not None:
        lines += [
            f"WARNING: This round resubmitted the book already measured in round {payload['repeated_round']} unchanged.",
            "The host keeps your best round, so a repeat buys nothing. Make a genuine material change next round.",
            "",
        ]

    if structural and not structural.get("passed", True):
        lines += [
            "## Structural admission failures (FIX THESE FIRST)",
            "",
            *[f"- {f}" for f in (structural.get("failures") or [])],
            "",
        ]

    if failures:
        lines += [
            "## Failed numerical checks",
            "",
            "Failed checks: " + ", ".join(failures),
            *(
                ["", "The engine refused your book with: " + payload["invalid_reason"]]
                if payload.get("invalid_reason")
                else []
            ),
            "",
            "Fix these checks first. Remember that BOTH cost-1.0 and cost-2.0 must pass every gate.",
            "",
        ]
        margin_lines = _failed_check_margins(payload, failures)
        if margin_lines:
            lines += ["## Your numbers against the failed gates", ""] + margin_lines + [""]
    elif payload.get("numerical_status") == "passed":
        lines += [
            "## Status: PASSED all book gates (both 1x and 2x costs)",
            "",
            "Passing the book gates is necessary, NOT sufficient to win.",
            "At the end of the tournament the organizer runs the pooled signal test against a risk-matched",
            "control (must show statistically significant >= 2%/yr excess across the fold fraction that",
            "binds this edition) AND evaluates all-weather generalization across the sealed gate beyond",
            "the wall and the catch-up tape. Every book that clears the process gates faces that gate",
            "blind — there is no development-score ranking to climb. Spend the next round strengthening",
            "economic signal edge, improving your weakest regime above, and proving stability under",
            "doubled costs and parameter perturbations.",
            "",
        ]

    return "\n".join(lines) + "\n"


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--team", required=True)
    parser.add_argument("--round", type=int, required=True)
    parser.add_argument("--out", default=None)
    parser.add_argument("--templates", default=None)
    parser.add_argument("--training", default=None, help="optional clipped training mount for synthetic crisis feedback")
    parser.add_argument("--stress-scenario", action="append", default=None,
                        help="crisis scenario(s) for per-round feedback (default: kit fast set)")
    parser.add_argument("--stress-severity", action="append", type=float, default=None,
                        help="severity ladder rung for per-round feedback (repeatable)")
    parser.add_argument("--stress-draw", type=int, default=None,
                        help="organizer stress draw seed for this team/round")
    parser.add_argument("--output-name", default="feedback")
    args = parser.parse_args(argv[1:])

    found, reason = news(args.stage, templates=Path(args.templates) if args.templates else None)
    if found is None:
        print(json.dumps(dict(team=args.team, round=args.round, measured=False, reason=reason)))
        return 0

    release_path = Path(args.release).resolve()
    structural = structural_admission(release_path, args.team, found["source"], found["configuration"])
    measured_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    if not structural["passed"]:
        # Still write actionable structural feedback into the lane so the team can repair immediately.
        empty_summary = dict(
            identity=None,
            invalid_reason="; ".join(structural["failures"]),
            numerical_status="structural_failed",
            period=None,
            full_path={},
            development={},
            folds={},
            views={},
            failures=structural["failures"],
        )
        destination, _ = publish_feedback_safe(
            args.stage,
            args.team,
            args.round,
            empty_summary,
            period=None,
            measured_at=measured_at,
            structural=structural,
            walk_forward=None,
            diagnostics={},
            measured_your_files=not found.get("fallback", False),
            name=args.output_name,
        )
        print(
            json.dumps(
                dict(
                    team=args.team,
                    round=args.round,
                    measured=False,
                    status="structural_failed",
                    failures=structural["failures"],
                    feedback=str(destination),
                ),
                sort_keys=True,
            )
        )
        return 0

    out = (
        Path(args.out)
        if args.out
        else release_path / "simple" / (args.team + "-r" + str(args.round))
    )
    report_path = out / "report.json"
    newest_input = max(found["source"].stat().st_mtime, found["configuration"].stat().st_mtime)
    if report_path.is_file() and report_path.stat().st_mtime >= newest_input:
        report = json.loads(report_path.read_text())
        print(json.dumps(dict(team=args.team, round=args.round, reused=str(report_path))))
    else:
        work = out
        if work.exists():
            work = out.with_name(out.name + "-attempt-" + time.strftime("%H%M%S"))
            while work.exists():
                time.sleep(1)
                work = out.with_name(out.name + "-attempt-" + time.strftime("%H%M%S"))
        if found.get("fallback"):
            staging = work / "template-lane"
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "strategy.py").write_bytes(found["source"].read_bytes())
            (staging / "configuration.json").write_bytes(found["configuration"].read_bytes())
            found = dict(found, lane=staging)
            print(
                json.dumps(
                    dict(team=args.team, round=args.round, note="lane empty; measuring the shipped template")
                )
            )
        report = measure(args.release, found["lane"], work, family=structural.get("assigned_family"))
        if work != out:
            if out.exists():
                shutil.rmtree(out)
            work.rename(out)

    summary = summarise(dict(report, root=str(out)))  # V64-A6: full transparent fold set, unfenced
    # Pass-1 leakage seal: pin the guard's fence from the frozen calendar, then the lane view is
    # the training projection only (write_feedback enforces it at the single choke point).
    from crypto_trade.tournament.v64.release import load_release as _load_release

    configure_seal_bounds(_load_release(release_path).design)
    walk_forward = compute_walk_forward(release_path, out, report,
                                        family=structural.get("assigned_family"))
    diagnostics = compute_diagnostics(out, report, research_ids=None)
    synthetic_crises = compute_synthetic_crises(
        release_path,
        found["lane"],
        training_mount=Path(args.training) if args.training else None,
        scenarios=args.stress_scenario,
        severities=args.stress_severity,
        draw=args.stress_draw,
    )
    # pass-5 F1: strip host filesystem identity from the organizer-side stress report before it
    # can enter any participant-visible payload (second layer: _LEAK_PATH guard at write sites).
    synthetic_crises = _host_neutral(synthetic_crises)
    # V64 spine: binding plateau — organizer replay, gate-name-only disclosure to the lane.
    plateau_full = compute_plateau(
        release_path,
        found["lane"],
        training_mount=Path(args.training) if args.training else None,
    )
    plateau_full = _host_neutral(plateau_full) if plateau_full is not None else None
    if isinstance(structural, dict):
        structural = dict(structural)
        plateau_block = (plateau_full or {}).get("plateau") or {}
        if plateau_full is None:
            # V64: every book must be plateau-audited. A silent skip is a defect, not a pass.
            raise RuntimeError(
                "V64 binding-plateau law: the plateau audit could not run (missing kit or "
                "training mount) — refusing to grade the round"
            )
        if plateau_full.get("error"):
            structural["failures"] = list(structural.get("failures") or []) + [
                "plateau_test_unrunnable"
            ]
            structural["passed"] = False
        elif not plateau_block.get("stable", True):
            structural["failures"] = list(structural.get("failures") or []) + [
                f"plateau_brittle:{str(b).split('=', 1)[0]}"
                for b in (plateau_block.get("brittle_params") or [])[:10]
            ]
            structural["passed"] = False
    # V64 wall law: pre-registered self-test is binding — absence or a claim-vs-replay
    # mismatch above tolerance is an integrity violation (fabrication channel, fail hard).
    selftest_full = compute_selftest(
        release_path,
        found["lane"],
        training_mount=Path(args.training) if args.training else None,
    )
    selftest_full = _host_neutral(selftest_full) if selftest_full is not None else None
    if isinstance(structural, dict):
        structural = dict(structural)
        if selftest_full is None:
            raise RuntimeError(
                "V64 self-test law: the replay could not run (missing kit or training mount) "
                "— refusing to grade the round"
            )
        if selftest_full.get("error"):
            structural["failures"] = list(structural.get("failures") or []) + [
                "self_test_artifacts_invalid"
            ]
            structural["passed"] = False
        else:
            _delta = selftest_full.get("integrity_delta")
            if _delta is None:
                structural["failures"] = list(structural.get("failures") or []) + [
                    "self_test_claim_missing"
                ]
                structural["passed"] = False
            elif float(_delta) > 0.05:
                structural["failures"] = list(structural.get("failures") or []) + [
                    "self_test_mismatch"
                ]
                structural["passed"] = False
    # Persist V64 metadata beside report.json so final reports & pre-holdout selection read structural + WF + synthetic crises.
    meta_sidecar = out / "v64_meta.json"
    meta_sidecar.write_text(
        json.dumps(
            dict(
                team=args.team,
                round=args.round,
                structural=structural,
                walk_forward=walk_forward,
                diagnostics=diagnostics,
                synthetic_crises=synthetic_crises,
                plateau=plateau_full,
                selftest=selftest_full,
                measured_at=measured_at,
            ),
            indent=2,
            sort_keys=True,
            default=str,
        )
        + "\n"
    )
    destination, _ = publish_feedback_safe(
        args.stage,
        args.team,
        args.round,
        summary,
        period=summary.get("period"),
        measured_at=measured_at,
        structural=structural,
        walk_forward=walk_forward,
        diagnostics=diagnostics,
        synthetic_crises=synthetic_crises,
        measured_your_files=not found.get("fallback", False),
        name=args.output_name,
    )
    cs = (synthetic_crises or {}).get("crisis_summary") or {}
    print(
        json.dumps(
            dict(
                team=args.team,
                round=args.round,
                measured=True,
                status=summary["numerical_status"],
                identity=summary["identity"],
                sharpe=(summary["full_path"] or {}).get("net_sharpe"),
                development_sharpe=(summary["development"] or {}).get("net_sharpe"),
                worst_regime=(walk_forward or {}).get("worst_regime"),
                walk_forward_all_pass=(walk_forward or {}).get("all_pass"),
                crises_passed=cs.get("passed"),
                crises_total=cs.get("total"),
                crises_failed=cs.get("failed"),
                max_crisis_dd=cs.get("max_crisis_dd"),
                failures=summary["failures"],
                feedback=str(destination),
            ),
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
