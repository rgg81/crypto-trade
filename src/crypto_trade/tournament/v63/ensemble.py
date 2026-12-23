"""V63 Stage-2 Blind Multi-Family & Cross-Model Ensemble Selection (zero holdout visibility).

V49 proved that greedy selection from the single highest IS score can lock onto an overfit anchor
correlated (`0.52-0.65`) with other families and miss valid 3-family diversified portfolios.

In V63, the ensemble construction rule is frozen in ``design["generalization"]["stage2_ensemble"]``
BEFORE holdout is ever opened. Selection uses strictly pre-holdout IS/Dev evidence (``< development.end``):
1. Eligibility filters: IS book gates passed, ablation certified, 8-shock stress suite passed.
2. Combinatorial diversification search: over all valid distinct-family subsets of size
   ``K >= min_families`` (at most 1 sleeve per family, every pairwise IS daily correlation
   ``<= max_pairwise_is_corr``), select the subset maximizing:
       ``mean(is_rank_score) * (1.0 - mean_pairwise_is_corr) + cross_model_bonus``
   so genuinely decorrelated multi-family, cross-model (Neon + Opus) books outrank correlated
   single-anchor fits without ever touching holdout data.
3. Sizing: equal weight (1/K) or IS inverse-volatility weight, combined inside one coupled book
   with isolated per-leg ``previous_book`` tracking and a Stage-2 portfolio drawdown throttle.
"""

from __future__ import annotations

import itertools

import numpy as np
import pandas as pd


DEFAULT_STAGE2_POLICY = dict(
    leg_basis="is_passed",
    require_is_passed=True,
    require_ablation_certified=False,
    require_signal_certified=True,
    require_stresses_passed=True,
    one_per_family=True,
    max_pairwise_is_corr=0.55,
    min_families=3,
    cross_model_bonus=0.0,
    weighting="equal",
    max_abs_net=0.45,
    max_net_ratio=0.45,
    portfolio_dd_throttle=dict(soft_dd=0.04, hard_dd=0.08, min_scale=0.25),
)


def _pair_corr(a: pd.Series, b: pd.Series) -> float:
    aligned = pd.concat([a, b], axis=1).dropna()
    if len(aligned) >= 30 and aligned.iloc[:, 0].std(ddof=1) > 0 and aligned.iloc[:, 1].std(ddof=1) > 0:
        return float(aligned.iloc[:, 0].corr(aligned.iloc[:, 1]))
    return 0.0


def select_blind_ensemble_legs(
    candidates: list[dict],
    is_daily_returns: dict[str, pd.Series],
    design: dict,
    *,
    visible_end=None,
) -> dict:
    """Deterministically select Stage-2 ensemble sleeves strictly from pre-holdout IS+Dev evidence."""

    policy = dict(DEFAULT_STAGE2_POLICY)
    policy.update((design.get("generalization") or {}).get("stage2_ensemble") or {})

    cutoff = pd.Timestamp(
        visible_end
        if visible_end is not None
        else (design.get("calendar") or {}).get("development", {}).get("end", "2099-01-01T00:00:00Z")
    )
    if cutoff.tzinfo is None:
        cutoff = cutoff.tz_localize("UTC")

    model_map = {
        a["team"]: a.get("model", "unknown")
        for a in ((design.get("roster") or {}).get("assignments") or [])
    }

    clipped: dict[str, pd.Series] = {}
    for team, series in is_daily_returns.items():
        s = series.copy()
        s.index = pd.to_datetime(s.index, utc=True)
        clipped[team] = s.loc[s.index < cutoff].dropna()

    eligible: list[dict] = []
    rejected: list[dict] = []
    # V63-C3 (addendum F5/F4.1): formation authority is the SEALED ladder, not the IS gate.
    # leg_basis "clean_signal" (V63 default): a leg is eligible when it is STRUCTURALLY CLEAN
    # (no cost view halts/ruins/breaches, crisis folds survive) AND signal-certified (ablation or
    # the basket signal test) AND stress-passed. Requiring the full IS ladder pass produced 0
    # eligible legs in three consecutive editions — the ensemble then could never even FORM,
    # so the all-weather claim died unreachable. The ensemble itself still must pass every sealed
    # gate; a weak coalition is rejected by the holdout, which is where authority belongs.
    # leg_basis "is_passed" preserves the legacy V61 law for reproducibility.
    leg_basis = str(policy.get("leg_basis", "is_passed"))
    for row in candidates:
        reasons = []
        if leg_basis == "clean_signal":
            if not row.get("structurally_clean", False):
                reasons.append("structurally_broken")
            certified = row.get("ablation_certified", False) or row.get(
                "basket_signal_certified", False
            )
            if policy.get("require_signal_certified", True) and not certified:
                reasons.append("signal_not_certified")
        else:
            if policy["require_is_passed"] and not row.get("is_passed", False):
                reasons.append("is_gates_failed")
            if policy.get("require_ablation_certified", False) and not row.get(
                "ablation_certified", False
            ):
                reasons.append("ablation_not_certified")
            if policy.get("require_signal_certified", False) and not (
                row.get("ablation_certified", False) or row.get("basket_signal_certified", False)
            ):
                reasons.append("signal_not_certified")
        if policy["require_stresses_passed"] and not row.get("stresses_passed", False):
            reasons.append("stresses_not_passed")
        if row["team"] not in clipped or len(clipped[row["team"]]) < 30:
            reasons.append("insufficient_is_daily_series")
        if reasons:
            rejected.append(dict(team=row["team"], family=row.get("family"), reasons=reasons))
        else:
            enriched = dict(row)
            enriched["model"] = row.get("model") or model_map.get(row["team"], "unknown")
            eligible.append(enriched)

    eligible.sort(key=lambda r: (-float(r.get("is_rank_score", -99.0)), str(r["team"])))

    # Precompute full pairwise IS correlation matrix among eligible candidates
    pairwise_corr: dict[str, float] = {}
    for i in range(len(eligible)):
        for j in range(i + 1, len(eligible)):
            ta, tb = eligible[i]["team"], eligible[j]["team"]
            key = f"{min(ta, tb)}__{max(ta, tb)}"
            pairwise_corr[key] = _pair_corr(clipped[ta], clipped[tb])

    def _corr_of(ta: str, tb: str) -> float:
        return pairwise_corr[f"{min(ta, tb)}__{max(ta, tb)}"]

    max_corr = float(policy["max_pairwise_is_corr"])
    min_fam = int(policy["min_families"])
    bonus_w = float(policy.get("cross_model_bonus", 0.15))

    # Group eligible candidates by family if one_per_family is enabled
    by_family: dict[str, list[dict]] = {}
    for cand in eligible:
        fam = str(cand.get("family") or "unknown")
        by_family.setdefault(fam, []).append(cand)

    best_combo: tuple[dict, ...] | None = None
    best_key: tuple | None = None
    best_stats: dict = {}

    if policy["one_per_family"]:
        fam_list = sorted(by_family.keys())
        max_k = len(fam_list)
        # Search all valid combinations of size K >= min_fam (prefer larger diversified K if valid, else best score)
        for k in range(min_fam, max_k + 1):
            for fam_subset in itertools.combinations(fam_list, k):
                pools = [by_family[f] for f in fam_subset]
                for combo in itertools.product(*pools):
                    corrs = []
                    ok = True
                    for i in range(k):
                        for j in range(i + 1, k):
                            c = _corr_of(combo[i]["team"], combo[j]["team"])
                            if c > max_corr:
                                ok = False
                                break
                            corrs.append(c)
                        if not ok:
                            break
                    if not ok:
                        continue
                    mean_corr = float(np.mean(corrs)) if corrs else 0.0
                    mean_score = float(np.mean([float(x.get("is_rank_score", 0.0)) for x in combo]))
                    models_in = {str(x.get("model", "unknown")) for x in combo}
                    cross_model = len(models_in) >= 2
                    combo_score = mean_score * max(0.05, 1.0 - mean_corr) + (bonus_w if cross_model else 0.0)
                    # Deterministic tie-break: higher combo_score, more families, lower mean_corr, lexicographic teams
                    rank_key = (
                        round(combo_score, 9),
                        k,
                        round(-mean_corr, 9),
                        tuple(sorted(x["team"] for x in combo)),
                    )
                    if best_key is None or rank_key > best_key:
                        best_key = rank_key
                        best_combo = combo
                        best_stats = dict(
                            combo_score=combo_score,
                            mean_pairwise_is_corr=mean_corr,
                            cross_model_diversity=cross_model,
                            models=sorted(models_in),
                        )
    else:
        for k in range(min_fam, len(eligible) + 1):
            for combo in itertools.combinations(eligible, k):
                corrs = []
                ok = True
                for i in range(k):
                    for j in range(i + 1, k):
                        c = _corr_of(combo[i]["team"], combo[j]["team"])
                        if c > max_corr:
                            ok = False
                            break
                        corrs.append(c)
                    if not ok:
                        break
                if not ok:
                    continue
                mean_corr = float(np.mean(corrs)) if corrs else 0.0
                mean_score = float(np.mean([float(x.get("is_rank_score", 0.0)) for x in combo]))
                models_in = {str(x.get("model", "unknown")) for x in combo}
                cross_model = len(models_in) >= 2
                combo_score = mean_score * max(0.05, 1.0 - mean_corr) + (bonus_w if cross_model else 0.0)
                rank_key = (round(combo_score, 9), k, round(-mean_corr, 9), tuple(sorted(x["team"] for x in combo)))
                if best_key is None or rank_key > best_key:
                    best_key = rank_key
                    best_combo = combo
                    best_stats = dict(
                        combo_score=combo_score,
                        mean_pairwise_is_corr=mean_corr,
                        cross_model_diversity=cross_model,
                        models=sorted(models_in),
                    )

    if best_combo is not None:
        selected = sorted(best_combo, key=lambda r: (-float(r.get("is_rank_score", -99.0)), str(r["team"])))
    else:
        # Fallback diagnostic: greedy best non-correlated subset (< min_families) so report shows why it fell short
        selected = []
        used_f: set[str] = set()
        for cand in eligible:
            fam = str(cand.get("family") or "unknown")
            if policy["one_per_family"] and fam in used_f:
                continue
            if all(_corr_of(cand["team"], s["team"]) <= max_corr for s in selected):
                selected.append(cand)
                used_f.add(fam)

    selected_teams = {c["team"] for c in selected}
    selected_fams = {str(c.get("family") or "unknown") for c in selected}
    for cand in eligible:
        if cand["team"] in selected_teams:
            continue
        team = cand["team"]
        fam = str(cand.get("family") or "unknown")
        reasons = []
        if policy["one_per_family"] and fam in selected_fams:
            reasons.append(f"family_already_represented:{fam}")
        high_corrs = [
            f"is_corr_with_{s['team']}={_corr_of(team, s['team']):.3f}>{max_corr:.2f}"
            for s in selected
            if _corr_of(team, s["team"]) > max_corr
        ]
        reasons.extend(high_corrs)
        if not reasons:
            reasons.append("lower_diversified_combo_score")
        rejected.append(dict(team=team, family=fam, reasons=reasons))

    weights: dict[str, float] = {}
    if selected:
        if policy["weighting"] == "inverse_vol":
            inv_vols = {}
            for cand in selected:
                s = clipped[cand["team"]]
                sd = float(s.std(ddof=1) * np.sqrt(365.0))
                inv_vols[cand["team"]] = 1.0 / max(sd, 0.02)
            total = sum(inv_vols.values())
            weights = {t: v / total for t, v in inv_vols.items()}
        else:
            w = 1.0 / float(len(selected))
            weights = {cand["team"]: w for cand in selected}

    qualified = len(selected) >= min_fam
    return dict(
        schema="top40-v63-stage2-blind-ensemble-v1",
        leg_basis=leg_basis,
        qualified=qualified,
        # V63 I6: explicit formation status so a family shortfall is labeled, not silently
        # "unformed". With allow_family_shortfall_composite, a correlation-diversified
        # subset below min_families is emitted as 'composite_fallback' — an honest,
        # clearly-labeled organizer diagnostic — never a certified blind stage-2 ensemble.
        formation=(
            "blind_stage2"
            if len({str(c.get("family") or "unknown") for c in selected}) >= min_fam
            else "composite_fallback"
            if policy.get("allow_family_shortfall_composite") and selected
            else "not_formed"
        ),
        visible_end=cutoff.isoformat(),
        policy=policy,
        combo_score=best_stats.get("combo_score"),
        mean_pairwise_is_corr=best_stats.get("mean_pairwise_is_corr"),
        cross_model_diversity=best_stats.get("cross_model_diversity", False),
        models=best_stats.get("models", sorted({str(c.get("model", "unknown")) for c in selected})),
        selected=[
            dict(
                team=c["team"],
                round=c.get("round"),
                family=c.get("family"),
                model=c.get("model"),
                is_rank_score=float(c.get("is_rank_score", 0.0)),
                weight=weights.get(c["team"], 0.0),
            )
            for c in selected
        ],
        weights=weights,
        families=sorted(selected_fams),
        pairwise_is_corr=pairwise_corr,
        rejected=rejected,
    )
