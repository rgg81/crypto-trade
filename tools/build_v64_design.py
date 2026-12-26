"""Build tournament/top40-v64/design.json — the forward-only edition.

Deterministic: inherits V63's frozen machine law byte-for-identity (execution, thresholds,
stresses, inference), replaces the GEOGRAPHY (visible slice now runs to the data floor; the
sealed phases move entirely into the future) and the LADDER CLASS (evidence_class=forward).
Fold regime tiering is computed from the basket path via the engine's own classifier — never
guessed. Identities that V64 must mint itself (calibration binding, kit, release) start null.

Usage:
    python tools/build_v64_design.py [--out tournament/top40-v64/design.json]
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from crypto_trade.tournament.v64 import design as design_mod  # noqa: E402
from crypto_trade.tournament.v64 import regime_evaluation  # noqa: E402

BASE_DESIGN = ROOT / "tournament" / "top40-v64" / "design.json"  # v64-string law base (forked from V63)
GENERATION = "a51f2dae5bf535c16bbb56aa64be6575eef06fafffe9c44b9c8c4e3a1ab94438"
DATA_START = "2021-10-04T00:00:00Z"
DATA_END = "2026-12-21T00:00:00Z"          # new-generation floor = wall (visible slice end)
FOLD_ORIGIN = "2022-01-03"                  # first Monday after a 12-week warm-up
N_FOLDS = 10                                # MAXIMUM_COMPONENT_TESTS=64 / (3 kinds x 2 costs)
FOLD_WEEKS = 25                             # 10 x 25w spans 2022-01-03..2026-11-16 (fits floor)
HOLDOUT = ("2027-01-18", "2029-01-15")      # 104 weeks, Monday boundaries, future at freeze
CATCHUP = ("2029-01-22", "2029-05-14")      # 16 weeks second confirmation, future
COSTS = {1.0, 2.0}


def monday(days_after: int, base: str) -> str:
    return (pd.Timestamp(base, tz="UTC") + pd.Timedelta(weeks=days_after)).strftime("%Y-%m-%d")


def fold_geometry() -> list:
    folds = []
    for k in range(N_FOLDS):
        start = monday(k * FOLD_WEEKS, FOLD_ORIGIN)
        end = monday((k + 1) * FOLD_WEEKS, FOLD_ORIGIN)
        folds.append(
            {
                "id": f"fold-{k + 1}",
                "fit_start": DATA_START,
                "fit_end": (pd.Timestamp(start, tz="UTC") - pd.Timedelta(days=7)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "start": f"{start}T00:00:00Z",
                "end": f"{end}T00:00:00Z",
            }
        )
    return folds


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "tournament" / "top40-v64" / "design.json"))
    args = ap.parse_args()

    base = json.loads(BASE_DESIGN.read_text())
    design = copy.deepcopy(base)
    design["runtime"] = design_mod.draft_design()["runtime"]  # V64: Python 3.13, CPU18, 1 thread

    # --- ladder geography -------------------------------------------------------------
    design["calendar"] = {
        "training": {"start": DATA_START, "end": f"{DATA_END[:10]}T00:00:00Z"},
        "development": {"start": DATA_START, "end": f"{DATA_END[:10]}T00:00:00Z"},
        "holdout": {"start": f"{HOLDOUT[0]}T00:00:00Z", "end": f"{HOLDOUT[1]}T00:00:00Z"},
        "catchup": {"start": f"{CATCHUP[0]}T00:00:00Z", "end": f"{CATCHUP[1]}T00:00:00Z"},
        "label_horizon_days": 7,
        "maturity_gap_days": 7,
        # NO reuse_disclosure: V64 seals nothing retrospective. Burned history is training-only,
        # disclosed via data.prior_exposure; the promotion gate lives entirely beyond coverage.
    }

    design["data"] = {
        "identity": GENERATION,
        "market": base["data"]["market"],
        "coverage": {"start": DATA_START, "end": DATA_END},
        "evidence_class": "forward",
        "prior_exposure": [
            {
                "period": {"start": "2023-07-03T00:00:00Z", "end": "2025-06-30T00:00:00Z"},
                "evidence": sha256_file(ROOT / "tournament/top40-v63/private/field-closeout/RANKING-FINAL.md"),
                "description": (
                    "V63's 104-week sealed holdout, revealed 2026-12-24 (seal-ledger). Organizer-"
                    "known outcomes; in V64 this span is TRAINING HISTORY only (public tape), "
                    "never a gate — the V64 gate windows are strictly future."
                ),
            },
            {
                "period": {"start": "2025-07-07T00:00:00Z", "end": "2026-11-24T00:00:00Z"},
                "evidence": sha256_file(ROOT / "tournament/top40-v63/private/field-closeout/FINAL-REPORT.md"),
                "description": (
                    "V62 reveal-all (2026-12-22) and V63 catchup (2026-12-25) opened this span; "
                    "training-only in V64. Additionally 2026-11-24 onward is under live paper-desk "
                    "observation on the superseded generation; the V64 forward gate begins "
                    "2027-01-18, after the V64 criteria freeze, and its bars do not exist when the "
                    "rules are written. NOTE (2026-12-25): all prior-edition numbers in this "
                    "registry were measured on generation 3766c1c6 (survivor-only universe, 80 "
                    "coins, no delistings — marked defective in the shared index); this edition "
                    "runs on the corrected generation a51f2dae."
                ),
            },
        ],
    }

    # --- folds + walk-forward law -------------------------------------------------------
    folds = fold_geometry()
    design["evaluation"]["folds"] = folds
    ev = design["evidence_policy"]
    ev["authorized_periods"] = [
        {"period": {"start": f["start"], "end": f["end"]}, "stage": "training"} for f in folds
    ]

    # regime tiering of folds — computed from the store's own basket path, never guessed
    from crypto_trade.tournament.v9 import data_repository
    from crypto_trade.tournament.v9.store import CausalStore

    store = CausalStore.open(
        data_repository.resolve_generation(GENERATION),
        verify=False,
        expected_id=GENERATION,
        kind="generation",
    )
    basket = regime_evaluation.basket_daily_equity(store)
    cls = design["regimes"]["classification"]
    windows = regime_mod_classes(basket, cls, DATA_START, HOLDOUT[0])
    crisis_ids, bear_ids = tier_folds(
        folds, windows, basket,
        crash_return=float(cls["crash_return"]), crash_drawdown=float(cls["crash_drawdown"]),
    )
    thr = design["evaluation"]["thresholds"]
    thr["crisis_fold_ids"] = crisis_ids
    thr["bear_fold_ids"] = bear_ids
    # R5-B (organizer ruling 2026-12-26, option B): sleeve-relative verdict references.
    # Fold wins and block signs are judged against the book's own beta-clamped / vol-matched
    # sleeve (generalization.fold_gates / block_sign_reliability), and the underwater clause is
    # measured RELATIVE to the tape's own longest burial in the window — "judge the model, not
    # the market". Thresholds themselves (0.625, 0.60, 13140h) are unchanged from the frozen V64
    # design; only the reference point moves from zero to the book's own market exposure.
    thr["fold_reference"] = "sleeve"
    thr["underwater_reference"] = "sleeve"
    for _pg in design["evaluation"]["phase_gates"].values():
        _pg["sign_test"]["reference"] = "sleeve"
    # R5-CF2: the crisis-SET budget follows V63's frozen derivation formula
    # `per_fold_loss * n_crisis * 2/3` (V63: 0.0225 x 2 x 2/3 = 0.03, unchanged provenance) with
    # the tier set RE-DERIVED on the corrected tape. Per-fold loss/DD caps stay frozen.
    if crisis_ids:
        thr["crisis_set_maximum_loss"] = round(
            float(thr["crisis_fold_maximum_loss"]) * len(crisis_ids) * 2.0 / 3.0, 6
        )

    counts = {}
    for w in windows:
        counts[w["regime"]] = counts.get(w["regime"], 0) + 1
    design["regimes"]["calibration"] = (
        f"basket path of generation {GENERATION[:8]}: {cls['block_weeks']}-week blocks with "
        f"crash_return={cls['crash_return']:+.0%} / crash_drawdown={cls['crash_drawdown']:.0%} "
        f"(when net<0) / rally_gain={cls['rally_gain']:+.0%} yield "
        f"{counts.get('crash', 0)} crash / {counts.get('rally', 0)} rally / {counts.get('chop', 0)} "
        f"chop windows across the V64 visible slice {DATA_START[:10]}..{DATA_END[:10]}. The forward "
        "gate windows (holdout 2027-01-18..2029-01-16, catchup 2029-01-22..2029-05-14) do not exist "
        "at freeze; their blocks are classified at gate close with these frozen thresholds. | "
        "V64: ladder is IS -> forward ONLY (organizer order 2026-12-25, 'do not leak any data, "
        "we must find generic models without cheating'); the burned 2023-07..2026-11 span is "
        "training-only and organizer retrospective diagnostics, never a promotion step."
    )
    design["regimes"]["evaluation_scope"] = ["development", "holdout", "catchup"]

    # --- generalization: stage-2 retired by omission; fold prose updated ----------------
    gen = design["generalization"]
    gen.pop("stage2_ensemble", None)
    fl = gen["fold_layers"]
    fl["rationale"] = (
        f"V64-A6: all {N_FOLDS} predeclared folds are the validation layer; team feedback shows "
        "every fold leg; the deep-dive ranker scores the minimax (worst fold mean Sharpe across "
        "cost scenarios). No hidden selection surface exists. Stage-2 ensemble is RETIRED (two "
        "editions, zero certified signal legs)."
    )
    # frozen_at stays null until the certification freeze step stamps it (freshness law reads it)

    design["calibration"] = None  # V64 must mint its own binding; V63's must not leak
    design["evidence_policy"]["calibration"] = None  # same binding; refilled at rebind
    design["state"] = "draft"

    design_mod.validate_design(design, require_frozen=False)
    Path(args.out).write_text(json.dumps(design, indent=2, sort_keys=True) + "\n")
    print(f"V64 DESIGN BUILT -> {args.out}")
    print(f"folds={len(folds)} crisis={crisis_ids} bear={bear_ids} regimes={counts}")
    print("validate_design(draft): OK")
    return 0


def regime_mod_classes(basket: pd.Series, cls: dict, start: str, stop: str) -> list:
    from crypto_trade.tournament.v64 import regimes as regimes_mod

    seg = basket[(basket.index >= pd.Timestamp(start, tz="UTC")) & (basket.index < pd.Timestamp(stop, tz="UTC"))]
    wins = regimes_mod.classify_regimes(
        seg,
        block_days=cls["block_weeks"] * 7,
        crash_drawdown=cls["crash_drawdown"],
        crash_return=cls.get("crash_return", -0.15),
        rally_gain=cls["rally_gain"],
    )
    return [
        {"start": w.start, "end": w.end, "regime": w.regime, "ret": w.basket_return} for w in wins
    ]


def tier_folds(folds: list, windows: list, basket: pd.Series, *, crash_return: float,
               crash_drawdown: float) -> tuple:
    """R5-CF1 (organizer ruling 2026-12-26, option B): fold-outcome tiering.

    A fold is CRISIS when its own basket outcome satisfies the design's frozen crash rule:
    `return <= crash_return` OR (`drawdown >= crash_drawdown` AND net-down). A fold is BEAR when
    its basket outcome is net-negative and not crisis (drift-down tape). The previous tiering
    flagged a fold crisis when it OVERLAPPED any crash regime block — on the corrected tape crash
    blocks are dense enough that all 10 folds became crisis, silently demanding ten consecutive
    crisis survivals. That was a data-correction artifact, not an editorial choice: the tier set
    is re-derived here from the frozen thresholds, and qualification._tier_sealed_verdict applies
    the identical rule to sealed windows. `windows` is retained for signature compatibility and
    diagnostics only.
    """
    crisis, bear = [], []
    for f in folds:
        s, e = pd.Timestamp(f["start"], tz="UTC"), pd.Timestamp(f["end"], tz="UTC")
        head = basket[(basket.index >= s) & (basket.index < e)]
        if len(head) < 2:
            continue
        b_ret = float(head.iloc[-1] / head.iloc[0] - 1.0)
        b_dd = float((1 - head / head.cummax()).max())
        if b_ret <= crash_return or (b_dd >= crash_drawdown and b_ret < 0.0):
            crisis.append(f["id"])
        elif b_ret < 0.0:
            bear.append(f["id"])
    return crisis, bear


if __name__ == "__main__":
    raise SystemExit(main())
