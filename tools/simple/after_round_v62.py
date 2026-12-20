"""Measure the lane a team leaves behind, and write rich V62 feedback for the next round.

V62 feedback law:
1. Structural admission checks (source review, <= 8 tunable parameter cap, assigned strategy family).
2. Walk-forward regime feedback (crash / rally / chop verdicts, beta-adjusted alpha, repair hint)
   computed strictly over research-visible windows up to ``calendar.development.end`` (fail-closed;
   never exposes holdout or catch-up).
3. Full cost-1.0 and cost-2.0 breakdown, per-fold table, beta/net/breadth/turnover/stop-share
   diagnostics so each team can iterate scientifically between rounds.

    python tools/simple/after_round_v62.py --release <release> --stage <stage> --team <team> --round N
"""

from __future__ import annotations

import argparse
import json
import re as _re
import os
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

from measure_v62 import measure, summarise  # noqa: E402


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
    """Enforce V62 structural admission: parameter budget, assigned family, and AST source review."""
    from crypto_trade.tournament.v9.platform import validate_configuration
    from crypto_trade.tournament.v9.source_review import SourceReviewError
    from crypto_trade.tournament.v9.source_review import review as source_review
    from crypto_trade.tournament.v62 import anti_overfit, templates
    from crypto_trade.tournament.v62.release import load_release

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
                pd.Timestamp(design["calendar"]["development"]["start"]) - pd.Timedelta(hours=1)
            )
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


def fence_research_only(summary: dict, research_ids: set[str]) -> dict:
    """P1: strip sealed-fold numbers out of the team-facing summary payload.

    Rows, counts and failure quotes referencing a sealed fold are removed from every cost view;
    gate NAMES stay (the team must know which checks exist) but never their sealed numbers."""
    kept = json.loads(json.dumps(summary))

    def _fold_rows(node):
        rows = (node.get("folds") or {}).get("rows") or []
        visible = [r for r in rows if r.get("fold") in research_ids]
        if rows and len(visible) != len(rows):
            node["folds"]["rows"] = visible
            node["folds"]["count"] = len(visible)
            node["folds"]["positive"] = sum(1 for r in visible if (r.get("net_return") or 0) > 0)
            node["folds"]["fraction"] = (
                node["folds"]["positive"] / len(visible) if visible else None
            )
            node["folds"]["sealed_layer_fenced"] = True

    _fold_rows(kept)
    for view in (kept.get("views") or {}).values():
        _fold_rows(view)
    sealed_failures = [f for f in kept.get("failures") or [] if "fold-" in str(f)]
    kept["failures"] = [f for f in kept.get("failures") or [] if f not in sealed_failures]
    return kept


def compute_walk_forward(release_path: Path, report_dir: Path, report: dict) -> dict | None:
    """Compute fail-closed V62 walk-forward regime feedback strictly through development.end."""
    from crypto_trade.tournament.v62 import walkforward
    from crypto_trade.tournament.v62 import fold_layers
    from crypto_trade.tournament.v62.regime_evaluation import (
        basket_daily_equity,
        classify_from_design,
        risk_budget_from_design,
    )
    from crypto_trade.tournament.v62.release import load_release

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

    visible_end = pd.Timestamp(design["calendar"]["development"]["end"])
    assert visible_end == pd.Timestamp(design["calendar"]["development"]["end"])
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
    )
    # Double-check fail-closed boundary on every returned window.
    for w in feedback.get("windows") or []:
        if pd.Timestamp(w["end"]) > visible_end:
            raise AssertionError("walk-forward feedback leaked a window past development.end")
    # P1 fold fencing: a window overlapping a sealed qualification fold would leak the very
    # numbers the team must never see, so those windows are withheld from feedback.
    sealed = set(fold_layers.layer_ids(design, "sealed"))
    if sealed:
        sealed_spans = [
            (pd.Timestamp(f["start"]), pd.Timestamp(f["end"]))
            for f in design["evaluation"]["folds"] if f["id"] in sealed
        ]
        before = list(feedback.get("windows") or [])
        kept = [
            w for w in before
            if not any(pd.Timestamp(w["start"]) < se and pd.Timestamp(w["end"]) > ss
                       for ss, se in sealed_spans)
        ]
        feedback["windows"] = kept
        feedback["fenced_windows"] = len(before) - len(kept)
        feedback["sealed_folds_fenced"] = sorted(sealed)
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

    V62: the organizer passes a per-team-per-round `draw` (victims/anchors re-roll inside the
    scenarios) so a fixed published tape can never be optimized into a checkbox by round 3;
    `severities` requests the degradation ladder (binary verdicts saturate — the slope is the
    signal). Feedback still ships aggregate verdicts only, never the draw itself.
    """
    from crypto_trade.tournament.v62.release import load_release

    release = load_release(release_path)
    kit_dir = Path(release.artifacts["kit"]["path"]).resolve().parent
    lab_script = kit_dir / "stress_lab.py"
    if not lab_script.is_file():
        return None
    t_root = training_mount
    if t_root is None:
        stage_train = Path.home() / ".top40v62-stage" / "training"
        cands = sorted(stage_train.glob("is-*"))
        t_root = cands[0] if cands else None
    if t_root is None or not Path(t_root).is_dir():
        return None

    with tempfile.TemporaryDirectory(prefix="v62-crisis-") as tmp:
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
    r"\bV(?!62\b)\d{2}\b|\bv(?!62\b)\d{2}\b"
    "|bur" + "ned|post" + "-mortem|REFLEC" + "TION|zero q" + "ualified|survi" + "vors"
)
_LEAK_TEAM = __import__("re").compile(r"\b[Tt]eam[- _]?\d{1,3}\b")
# organizer filesystem knowledge never belongs in a lane payload (pass-4 F9)
_LEAK_PATH = __import__("re").compile(
    r"/home/roberto|/mnt/[a-z]/|\.top40v62-stage|crypto-trade-data|calibration-[0-9a-f]{12}"
    r"|private/kit|release/[0-9a-f]{64}|state/top40v62/|top40-v62/private/"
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


def _guard_no_leak(text, where, own=None):
    """Pass-2 HIGH-3 (pass-3 corrected): scan the COMPLETE composed participant-visible payload
    at the write site. The lane's OWN team id legitimately appears in its own feedback and in
    structural repair failures; FOREIGN team ids are the cross-lane leak. Prior-edition prose is
    blocked unconditionally."""
    hit = _LEAK_PROSE.search(str(text))
    if hit:
        raise AssertionError(f"participant-visible leak blocked at {where}: {hit.group(0)!r}")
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
    payload = {key: value for key, value in summary.items() if key != "period"}
    payload.update(
        schema="top40-v62-simple-feedback-v2",
        team=team,
        round=number,
        measured_at=measured_at,
        period=period,
        structural=structural,
        walk_forward=walk_forward,
        diagnostics=diagnostics or {},
        synthetic_crises=synthetic_crises,
        interpretation=(
            "Measured by the host from the files you left in the lane at the end of the round. "
            "This is the same engine and the same gates as every other measurement; nothing in "
            "this record is a self-reported number. Holdout and catch-up remain strictly sealed."
        ),
        measured_your_files=measured_your_files,
    )
    repeated = repeated_book(stage, payload.get("identity"))
    if repeated is not None:
        payload["repeated_round"] = repeated
    prev_fb_path = lane / "previous-round" / "feedback.json"
    if prev_fb_path.is_file():
        try:
            prev_fb = json.loads(prev_fb_path.read_text())
            prev_full = prev_fb.get("full_path") or {}
            prev_v2 = (prev_fb.get("views") or {}).get("cost-2.0") or {}
            prev_diag = prev_fb.get("diagnostics") or {}
            cur_full = payload.get("full_path") or {}
            cur_v2 = (payload.get("views") or {}).get("cost-2.0") or {}
            cur_diag = payload.get("diagnostics") or {}
            payload["risk_delta"] = dict(
                prev_round=prev_fb.get("round"),
                prev_vol=prev_full.get("annualized_volatility_fraction"),
                cur_vol=cur_full.get("annualized_volatility_fraction"),
                prev_dd=prev_full.get("account_drawdown"),
                cur_dd=cur_full.get("account_drawdown"),
                prev_sh2x=prev_v2.get("net_sharpe"),
                cur_sh2x=cur_v2.get("net_sharpe"),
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
    """A crisp, actionable V62 verdict with cost-1x/2x, folds, and walk-forward regime feedback."""
    from crypto_trade.tournament.v62 import walkforward

    full = payload.get("full_path") or {}
    development = payload.get("development") or {}
    views = payload.get("views") or {}
    v2 = views.get("cost-2.0") or {}
    dev2 = v2.get("development") or {}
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
        f"structural_passed   {structural.get('passed', 'n/a')} "
        f"(family={structural.get('declared_family')}, "
        f"params={structural.get('tunable_params')}/{structural.get('max_tunable_params')})",
        "",
        "## Headline performance (cost-1.0 / cost-2.0)",
        "",
        f"net Sharpe          {num(full.get('net_sharpe'))} / {num(v2.get('net_sharpe'))}",
        f"development Sharpe  {num(development.get('net_sharpe'))} / {num(dev2.get('net_sharpe'))}   (needs >= 0.50 at BOTH costs)",
        f"net return          {num(full.get('net_return'), 100.0)}% / {num(v2.get('net_return'), 100.0)}%",
        f"dev net return      {num(diag.get('development_net_return'), 100.0)}%",
        f"ann. volatility     {num(full.get('annualized_volatility_fraction'), 100.0)}%",
        f"mean gross          {num(full.get('mean_gross_exposure'))}",
        f"account drawdown    {num(full.get('account_drawdown'), 100.0)}% / {num(v2.get('account_drawdown'), 100.0)}%   (limit 12%)",
        f"worst day           {num(full.get('worst_day_return'), 100.0)}%   (limit -4.0%)",
        f"underwater          {num(full.get('maximum_underwater_hours'), 1.0, 0)} h   (limit 13,140)",
        f"turnover (1-way/yr) {num(full.get('annualized_one_way_turnover'))}   (limit 104)",
        f"fill cost / yr      {num(full.get('annualized_fill_cost_fraction'), 100.0)}% / {num(v2.get('annualized_fill_cost_fraction'), 100.0)}%   (limit 5%)",
        f"market beta         {num(diag.get('market_beta'))}   (dev {num(diag.get('development_market_beta'))}, limit |beta| <= 0.50)",
        f"max |net exposure|  {num(diag.get('maximum_absolute_net_exposure'))}   (limit <= 0.45)",
        f"max |net|/gross     {num(diag.get('maximum_declared_net_exposure'))}   (limit <= 0.50 — net_to_gross_ratio)",
        f"bear folds (research view) mean Sh {num(diag.get('bear_fold_mean_sharpe'))} (>= 0.0), max DD {num(diag.get('bear_fold_max_drawdown'), 100.0)}% (<= 10.0%)",
        f"max symbol share    {num(full.get('maximum_symbol_gross_share'))}   (limit <= 0.25)",
        f"active hours        {num(full.get('active_hour_fraction'), 100.0)}%   (limit >= 10%)",
        f"stop exit share     {num(diag.get('stop_share'), 100.0)}% ({diag.get('stop_exits', 'n/a')}/{diag.get('fills_total', 'n/a')} fills)",
        "",
    ]

    folds = (payload.get("folds") or {}).get("rows") or []
    folds2 = (v2.get("folds") or {}).get("rows") or []
    folds2_map = {r["fold"]: r for r in folds2}
    if folds:
        lines.append(
            "## Training folds — RESEARCH layer only (qualification folds are sealed; the all-fold "
            ">= 5/8 positive gate still runs organizer-side)"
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
            f"## Round-over-round risk discipline (Round {rd['prev_round']} -> Round {payload['round']})",
            "",
            f"ann. volatility     {num(rd.get('prev_vol'), 100.0)}% -> {num(rd.get('cur_vol'), 100.0)}%",
            f"account drawdown    {num(rd.get('prev_dd'), 100.0)}% -> {num(rd.get('cur_dd'), 100.0)}%",
            f"cost-2.0 Sharpe     {num(rd.get('prev_sh2x'))} -> {num(rd.get('cur_sh2x'))}",
            f"bear-fold Sharpe    {num(rd.get('prev_bear_sh'))} -> {num(rd.get('cur_bear_sh'))}",
            "",
        ]

    wf = payload.get("walk_forward")
    if isinstance(wf, dict) and wf.get("regimes"):
        lines.append("## Walk-forward regime feedback (research-visible through development.end ONLY)")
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
            "control (must show statistically significant >= 2%/yr excess across >= 5/8 folds) AND evaluates",
            "all-weather generalization across unseen holdout and catch-up regimes (ranked by worst-regime",
            "Sharpe minus forward-decay penalty). Spend the next round strengthening economic signal edge,",
            "improving your weakest regime above, and proving stability under doubled costs and parameter perturbations.",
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
        destination, _ = write_feedback(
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
        report = measure(args.release, found["lane"], work)
        if work != out:
            if out.exists():
                shutil.rmtree(out)
            work.rename(out)

    summary = summarise(dict(report, root=str(out)))
    from crypto_trade.tournament.v62 import fold_layers as _fl
    from crypto_trade.tournament.v62.release import load_release as _load_release

    _design = _load_release(release_path).design
    _research = set(_fl.layer_ids(_design, "research"))
    _sealed = set(_fl.layer_ids(_design, "sealed"))
    if _sealed:
        summary = fence_research_only(summary, _research)
    walk_forward = compute_walk_forward(release_path, out, report)
    diagnostics = compute_diagnostics(out, report, research_ids=_research or None)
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
    # Persist V62 metadata beside report.json so final reports & pre-holdout selection read structural + WF + synthetic crises.
    meta_sidecar = out / "v62_meta.json"
    meta_sidecar.write_text(
        json.dumps(
            dict(
                team=args.team,
                round=args.round,
                structural=structural,
                walk_forward=walk_forward,
                diagnostics=diagnostics,
                synthetic_crises=synthetic_crises,
                measured_at=measured_at,
            ),
            indent=2,
            sort_keys=True,
            default=str,
        )
        + "\n"
    )
    destination, _ = write_feedback(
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
