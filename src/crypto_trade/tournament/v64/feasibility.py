"""I1 feasibility-before-freeze, V64-A1 engine-replay form: prove the law is satisfiable by LEGAL
books on the frozen tape BEFORE criteria freeze.

V58 law failure: the development tape made the scorecard unsatisfiable for any legal book — 0/36
on the IS field, and the same wall survived holdout and catchup. The fix that matters is not any
single threshold: a new edition must PROVE its law satisfiable — by legal means — BEFORE freeze.

V61's certificate was withdrawn as invalid (V64 review addendum F1, verified against the code):
its witnesses were long-only daily toy simulations with zero fees, no funding, ``declared_net_ratio
=None`` bypassing the ratio gate, and a risk-free daily carry subsidy (``feasibility_carry_daily``,
0.0005/d ~ +20%/yr) added on exactly the flat/crash days where the law would otherwise reject the
witness. The toy proved the REGIME-LEG STRUCTURE reachable, not that a full legal ladder pass is
reachable. ``feasibility_carry_daily`` is DELETED from V64 law (design validation refuses it).

V64-A1 replaces the toy with ENGINE REPLAYS: each reference witness is a kit-legal ``strategy.py``
(passes the same AST source review participants face), executed by the same coupled engine with
real fees, slippage, funding, participation caps, lifecycle and the account governor, and judged
by the exact field graders (``evaluate_numerical`` -> per-fold gates, the development phase
scorecard_gate, structural ceilings) at BOTH cost scenarios.

Feasibility verdict (development phase, the phase teams iterate against — sealed phases are never
design feedback):

    feasible   = at least TWO legal witnesses pass every development obligation at 1x AND 2x costs
                 (V64-IMPROVEMENTS A1: freeze blocked unless ≥2 legal baselines pass on the real
                 engine; the alternative "1 blind Stage-2 ensemble" branch is not implemented —
                 the witness bar is the operative law this edition)
    nontrivial = flat_cash and near_zero both FAIL (a law everything passes is no law)

Witnesses and certificates are organizer-side existence proofs. Nothing here is participant-visible.
The certificate is bound to the exact design digest + generation, so any criteria edit invalidates
it (B8). Run the tool on the freeze-DRAFT design (state="frozen") before building the release; any
later law edit requires a fresh certificate.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from . import regime_evaluation

SCENARIOS = ("cost-1.0", "cost-2.0")


def design_digest(design: dict) -> str:
    """Canonical SHA-256 of the design dict — binds the feasibility certificate to an exact design."""
    canonical = json.dumps(design, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _drawdown(equity: pd.Series) -> float:
    values = np.asarray(equity, dtype=float)
    if values.size == 0:
        return 0.0
    peak = np.maximum.accumulate(values)
    return float(-np.min(values / peak - 1.0))


# ------------------------------------------------------------------ legal reference witnesses
#
# Every source is written the way a participant must write it: t62sdk-only, symbols from the
# universe (no ticker literals), no dates, no epochs, deterministic (no RNG), <=8 numeric
# configuration parameters, the two SDK risk layers. The AST review runs BEFORE the replay inside
# feasibility_report; a witness that fails review is a law bug, not a tolerance.

_COMMON_IMPORTS = (
    "import numpy as np\n"
    "import pandas as pd\n\n"
    "from t62sdk import (\n"
    "    Book, Position, crash_de_risk_scale, drawdown_risk_scale, dual_window_vol,\n"
    "    enforce_exposure_limits, factor_health_scale, stop_from_vol,\n"
    ")\n"
)

_WITNESS_SOURCE_BODY = '''
def build_strategy(configuration):
    mode = str(configuration.get("mode", "tilt"))
    lookback = int(configuration.get("lookback_hours", 672))
    horizon = int(configuration.get("momentum_hours", 168))
    per_side = int(configuration.get("per_side", 8))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))
    target = float(configuration.get("vol_target", 0.10))

    class Witness:
        def __init__(self):
            # Own realised per-decision book returns: the causal history factor_health_scale
            # needs. The kit teaches this risk layer; a witness that ignores it is not a
            # representative of what the kit lets a team build.
            self.period_returns = []
            self.prev_weights = None
            self.prev_prices = None

        def decide(self, ctx):
            if mode == "flat" or getattr(ctx.account, "halted", False):
                self.prev_weights = None
                return Book(())
            universe = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=max(lookback, 960), symbols=universe)
            close = close.dropna(axis=1, how="all")
            if close.empty or close.shape[1] < 2 * per_side:
                return Book(())
            # Mark-to-market the PREVIOUS book over the held interval (causal, no future bars).
            if self.prev_weights is not None and self.prev_prices is not None:
                cols = [s for s in self.prev_weights.index if s in close.columns]
                if cols:
                    now = close[cols].iloc[-1]
                    base = self.prev_prices[cols]
                    ok = (base > 0.0) & np.isfinite(now) & np.isfinite(base)
                    if bool(ok.any()):
                        move = (now[ok] / base[ok]) - 1.0
                        self.period_returns.append(
                            float((move * self.prev_weights[cols][ok]).sum())
                        )
            if mode == "carry":
                fund = ctx.funding(days=max(1, horizon // 24), symbols=universe)
                if fund.empty or "rate" not in fund:
                    return Book(())
                rate = fund.groupby("symbol")["rate"].mean().dropna()
                rate = rate[[s for s in rate.index if s in close.columns]]
                if len(rate) < 2 * per_side:
                    return Book(())
                # V64 I1 run-3: a real funding desk harvests liquid basis, not tail-alt price
                # risk. Names below the median 28d quote volume of the traded cross-section stay
                # OUT of both legs — their "carry" is a directional bet dressed as harvest.
                qv = ctx.bars("quote_volume", hours=28 * 24, symbols=list(rate.index))
                if not qv.empty:
                    liquid = qv.mean().dropna()
                    if len(liquid) >= 2 * per_side:
                        keep_liq = liquid[liquid >= float(liquid.median())].index
                        if len(keep_liq) >= 2 * per_side:
                            rate = rate[[s for s in rate.index if s in keep_liq]]
                # V64 I1 run-2: a harvest leg must not stand in front of the knife or the
                # melt-up. Names down >30% over 7d stay OUT of the long leg (freefall
                # reversion knifes through a Terra-type fold); names up >45% over 7d stay OUT
                # of the short leg (crowded-short squeezes run the harvest over into the tape,
                # the post-FTX shape). The veto only applies while it preserves the book.
                ref = close.iloc[-max(1, min(len(close) - 1, 7 * 24))]
                r7 = (close.iloc[-1] / ref.where(ref > 0.0) - 1.0).reindex(rate.index)
                keep = ((r7 > -0.30) & (r7 < 0.45)).fillna(False)
                if int(keep.sum()) >= 2 * per_side:
                    rate = rate[keep]
                ranked = rate.sort_values(ascending=False)
                shorts = sorted(ranked.index[:per_side])
                longs = sorted(ranked.index[-per_side:])
                # Funding-regime lean: DEEPLY NEGATIVE mean funding marks crowded shorts paying
                # to stay short — the squeeze shape (March-2022 bounce, post-FTX melt) — so the
                # lean goes LONG-heavy there, not deeper into the crowd. DEEPLY POSITIVE funding
                # marks crowded longs about to be force-sold — lean short. Both tails keep BOTH
                # legs alive (never a naked book); the lean only tilts the harvest against the
                # crowd that is about to be unwound.
                fmean = float(rate.mean())
                if fmean < -0.00025:
                    w_long, w_short = 0.65, 0.35
                elif fmean > 0.00020:
                    w_long, w_short = 0.35, 0.65
                else:
                    w_long, w_short = 0.50, 0.50
                unit = pd.Series(0.0, index=longs + shorts, dtype=float)
                unit.loc[longs] = w_long / float(per_side)
                unit.loc[shorts] = -w_short / float(per_side)
                # Carry-sign discipline (run-3): a desk does not PAY to hold the book. The
                # expected funding PnL of the constructed legs is -sum(w_i * rate_i) per hour;
                # when the chosen legs are net payers the harvest is a pure directional bet
                # and size comes down hard until the crowd unwinds.
                expected_carry = -float((unit * rate.reindex(unit.index)).sum())
                if expected_carry < 0.0:
                    unit = unit * 0.40
            else:
                if len(close) <= horizon:
                    return Book(())
                score = (close.iloc[-1] / close.iloc[-1 - horizon] - 1.0).dropna()
                score = score[score != 0.0]
                if len(score) < 2 * per_side:
                    return Book(())
                ranked = score.sort_values()
                if mode == "cross_sectional":
                    shorts = list(ranked.index[:per_side])
                    longs = list(ranked.index[-per_side:])
                    unit = pd.Series(0.0, index=longs + shorts, dtype=float)
                    unit.loc[longs] = 0.5 / float(per_side)
                    unit.loc[shorts] = -0.5 / float(per_side)
                    # Run13 anatomy: the NR legs' bear-fold losses concentrate exactly where
                    # breadth collapses (crowded winners crack, beaten-down losers knife).
                    # A cascade breadth-veto halves SIZE — both legs stay alive and balanced,
                    # the kit's own regime-risk layer applied to the relative-value sleeve.
                    if float((score > 0.0).mean()) <= 0.35:
                        unit = unit * 0.5
                elif mode == "breakout":
                    # V64 I1 run-5 witness: the Donchian vol-breakout archetype with
                    # stop-managed exits — the shape that earned in the 2022 collapse quarters
                    # (breakdown shorts) and the 2023 release (breakout longs). Run-4 defect
                    # fixed: a squeeze filter evaluated ON the break day rejects everything,
                    # because breakouts ARE volatility expansion; the squeeze must be measured
                    # BEFORE the break (compressed coils release hardest). Entry: 40d-high
                    # close with 7d-ago vol compression; or 40d-low close (continuation
                    # shorts — the 2022 revenue engine). Knife-catch longs are impossible by
                    # construction (a long requires a NEW HIGH); melt-chasing shorts are
                    # capped so the book never shorts vertical squeezes.
                    bd = max(20, int(configuration.get("breakout_days", 40))) * 24
                    sq = max(10, int(configuration.get("squeeze_days", 14))) * 24
                    need = bd + sq + 8
                    if len(close) <= need:
                        # The shared header fetches max(lookback,960) hours; a Donchian book
                        # needs break-window + coil-window bars (+ slack for the shifts).
                        close = ctx.bars("close", hours=max(lookback, need + 48), symbols=universe)
                        close = close.dropna(axis=1, how="all")
                    if len(close) <= need or close.shape[1] < 2:
                        return Book(())
                    prior_high = close.shift(1).rolling(bd, min_periods=bd // 2).max().iloc[-1]
                    prior_low = close.shift(1).rolling(bd, min_periods=bd // 2).min().iloc[-1]
                    last = close.iloc[-1]
                    lr = np.log(close.where(close > 0.0) / close.where(close > 0.0).shift(1))
                    rv_num = lr.rolling(sq, min_periods=sq).std()
                    rv_den = lr.rolling(bd, min_periods=bd).std()
                    rv_ratio = rv_num / rv_den.where(rv_den > 0.0)
                    coil = (rv_ratio.shift(max(24, sq // 2)).iloc[-1] < 0.85).fillna(False)
                    r7 = (last / close.iloc[-max(1, min(len(close) - 1, 7 * 24))] - 1.0)
                    mask_l = (last > prior_high).fillna(False)
                    longs = list(mask_l[mask_l].index)
                    if coil.any():
                        coiled = [s for s in longs if bool(coil.get(s, False))]
                        longs = coiled or longs
                    mask_s = (last < prior_low).fillna(False)
                    shorts = [
                        s for s in mask_s[mask_s].index
                        if float(r7.get(s, 0.0)) < 0.45
                    ]
                    ranked_l = sorted(
                        longs, key=lambda s: float(last[s] / max(prior_high[s], 1e-12)),
                        reverse=True,
                    )[:per_side]
                    ranked_s = sorted(
                        shorts, key=lambda s: float(max(prior_low[s], 1e-12) / last[s]),
                        reverse=True,
                    )[:per_side]
                    if len(ranked_l) + len(ranked_s) < 2:
                        return Book(())
                    unit = pd.Series(0.0, index=ranked_l + ranked_s, dtype=float)
                    if ranked_l:
                        unit.loc[ranked_l] = 0.5 / float(len(ranked_l))
                    if ranked_s:
                        unit.loc[ranked_s] = -0.5 / float(len(ranked_s))
                else:  # "tilt": the legal shape of a trend sleeve — the kit SDK projects any
                    # book without an opposite leg to zero, so every state is a hedged tilt whose
                    # SIGN follows the regime. Breadth (share of the universe with positive
                    # lookback momentum) drives the lean: net-long in risk-on, net-short when the
                    # tape is broadly breaking down (the shape that turns collapse-era folds into
                    # crisis defence), balanced in between. Every leg stays inside the SDK
                    # net-ratio and exposure ceilings.
                    n_short = max(4, per_side // 2)
                    breadth = float((score > 0.0).mean())
                    if breadth >= 0.55:
                        w_long, w_short = 0.72, 0.28
                    elif breadth <= 0.35:
                        w_long, w_short = 0.28, 0.72
                    else:
                        w_long, w_short = 0.50, 0.50
                    longs = list(ranked.index[-per_side:])
                    shorts = list(ranked.index[:n_short])
                    unit = pd.Series(0.0, index=longs + shorts, dtype=float)
                    unit.loc[longs] = w_long / float(per_side)
                    unit.loc[shorts] = -w_short / float(n_short)

            returns = np.log(close.where(close > 0.0) / close.where(close > 0.0).shift(1))
            pvol = dual_window_vol(returns, unit)
            # The three causal risk layers the kit teaches: account drawdown governor, acute
            # market-crash throttle, and the book's own factor-health scale on its realised
            # weekly streak. A witness without them is not the strongest kit-legal book.
            dd_scale = drawdown_risk_scale(ctx.account, soft_dd=0.04, hard_dd=0.09, min_scale=0.20)
            crash_scale = crash_de_risk_scale(close)
            health = factor_health_scale(self.period_returns, floor=0.35, lookback=8)
            risk_scale = float(dd_scale) * float(crash_scale) * float(health)
            gross = max(0.0, min((target * risk_scale) / max(float(pvol), 1e-6), 0.90))
            weights = enforce_exposure_limits(unit * gross, ctx.limits)
            if weights.empty:
                self.prev_weights = None
                return Book(())
            daily_vol = returns[list(weights.index)].tail(7 * 24).std() * np.sqrt(24.0)
            default_stop = float(np.clip(0.08, ctx.limits.min_stop, ctx.limits.max_stop))
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits).fillna(default_stop)
            positions = [
                Position(symbol, float(weight), float(stops.get(symbol, default_stop)))
                for symbol, weight in sorted(weights.items())
            ]
            # Remember the book and the prices it was struck at; the next decision marks it
            # to market to feed the causal health layer.
            self.prev_weights = weights.astype(float)
            self.prev_prices = close[list(weights.index)].iloc[-1].astype(float)
            return Book(tuple(positions))

    return Witness()
'''

WITNESS_SOURCE = _COMMON_IMPORTS + _WITNESS_SOURCE_BODY

DEGENERACY_WITNESSES = ("flat_cash", "near_zero")

WITNESS_SOURCES: dict[str, dict] = {
    # B8 degeneracy probes: NOTHINGNESS and near-nothingness. Both MUST fail the law.
    "flat_cash": dict(
        family="carry",  # judged as a (bad) carry sleeve; it must fail regardless of tier
        configuration={"mode": "flat"},
    ),
    "near_zero": dict(
        family="neutral_relative_value",
        configuration={"mode": "cross_sectional", "vol_target": 1e-07, "per_side": 4},
    ),
    # Legal witnesses: the tier archetypes a team can actually build under the kit SDK.
    # V64 R5-B rebind (2026-12-26, sweep-3 evidence, organizer fixtures NOT team criteria):
    # the corrected generation is a ~10x wider universe with a far rougher equal-weight tape;
    # the V63-era vol targets (0.08-0.12) left every witness under the vol-footprint floor and
    # the melt-up clauses. These are the honest kit shapes that clear footprint at the sizes a
    # real desk would run; they were swept blind on the visible slice only (state/top40v64/
    # sweep-3.json, 0/8 passes under the pre-B law — the B package, not the configs, is what
    # changes their verdict).
    # V64 R6 rebind (2026-12-27, sweep-4..8 evidence, organizer fixtures NOT team criteria):
    # sweeps measured the legal geometry on the corrected tape. The pre-R6 tilt shape (vt 0.40)
    # halted inside the whole-path execution_liquidity overlay; the two shapes below are the
    # sweep-6 tilts that passed every per-scenario binding check at BOTH cost tiers and every
    # other host stress, and whose only failure was the survival-duplicate el interaction that
    # the R6 ruling repaired by re-scoping the el damage grade to the named episode (all
    # ceilings frozen at their published values). These are honest kit shapes a team can build.
    "momentum_tilt": dict(
        family="trend",
        configuration={
            "mode": "tilt", "vol_target": 0.18, "stop_multiple": 1.5,
            "per_side": 10, "momentum_hours": 168,
        },
    ),
    "momentum_tilt_fast": dict(
        family="trend",
        configuration={
            "mode": "tilt", "vol_target": 0.19, "stop_multiple": 1.25,
            "per_side": 10, "momentum_hours": 168,
        },
    ),
    "carry_harvest": dict(
        family="carry",
        configuration={
            "mode": "carry", "vol_target": 0.25, "stop_multiple": 1.5,
            "per_side": 7, "momentum_hours": 168,
        },
    ),
    # V64 I1 run-4: the CTA archetype. The bear-slice cadence wall (4/5 absolute-positive
    # quarters across 2022's collapse-year folds) is exactly what squeeze-release breakouts
    # earned through; a witness set without it cannot demonstrate the law is satisfiable by
    # a book that did not know the tape.
    "breakout_rider": dict(
        family="trend",
        configuration={
            "mode": "breakout", "vol_target": 0.35, "per_side": 8,
            "breakout_days": 20, "squeeze_days": 7, "stop_multiple": 2.0,
        },
    ),
    "template_nrv": dict(
        family="neutral_relative_value",
        configuration={
            "mode": "cross_sectional", "vol_target": 0.30, "stop_multiple": 1.5,
            "per_side": 8, "momentum_hours": 504,
        },
    ),
}


# ------------------------------------------------------------------ engine replay + verdicts


def _scenario_verdict(scenario: dict, phase: str) -> dict:
    """Extract the field-grader verdicts from one engine scenario of an evaluate_numerical report.

    Reads only the grader's own outputs: per-fold gates, the phase gate (scorecard_gate: structural
    + regime scorecard + block sign), and the account survival flags. Never re-implements a check.
    """
    folds = {
        name: (fold.get("gates") or {}).get("status")
        for name, fold in (scenario.get("folds") or {}).items()
    }
    block = (scenario.get("phases") or {}).get(phase) or {}
    gates = block.get("gates") or {}
    checks = gates.get("checks") or {}
    # V64 mirror fix: the field grader itself declares the visible-slice phase gate
    # process-only (gate_policy) when development == training; the certificate must not
    # re-impose an authority the edition abolished (that made I1 stricter than the field).
    phase_gate_binding = str(block.get("gate_policy") or "") != "process_only_visible_slice"
    card = gates.get("scorecard_detail") or {}
    sign = gates.get("sign_detail") or {}
    captures = [
        w.get("vol_scaled_capture")
        for w in (card.get("windows") or [])
        if w.get("regime") == "rally" and w.get("vol_scaled_capture") is not None
    ]
    alive = not any(
        scenario.get(key) for key in ("account_halted", "account_ruined", "operational_halt")
    )
    return dict(
        fold_statuses=folds,
        folds_all_passed=bool(folds) and all(s == "passed" for s in folds.values()),
        phase_gate_status=gates.get("status", "missing"),
        phase_gate_binding=phase_gate_binding,
        phase_gate_failures=list(gates.get("failures") or [])[:12],
        # V64 adversarial pass-1 F2: the grader's OWN per-scenario generalization summary
        # (positive_fold_fraction, crisis/bear fold resilience, account safety, phase health)
        # is part of the certificate law. The subset read of runs 6-8 let witnesses pass the
        # certificate while numerical_status said FAILED on the same receipts.
        generalization_status=(scenario.get("generalization") or {}).get("status", "missing"),
        # Pass-2 F1 (observability): name the generalization checks that BIND, not just the bit.
        # V64 spine: checks the field itself demotes to advisory on never-cross-wall replays
        # (absolute-profit fold checks under wall geography) do not bind the certificate.
        generalization_failed_checks=[
            k
            for k, v in ((scenario.get("generalization") or {}).get("checks") or {}).items()
            if v is not True
            and k not in ((scenario.get("generalization") or {}).get("advisory_checks") or {})
        ],
        scorecard_status="passed" if checks.get("regime_scorecard") else "failed",
        sign_status="passed" if checks.get("block_sign_reliability") else "failed",
        positive_fraction=sign.get("positive_fraction"),
        rally_capture_max=(round(max(captures), 6) if captures else None),
        account_alive=alive,
        net_return=float(block.get("net_return") or 0.0),
        sharpe=float(block.get("net_sharpe") or 0.0),
        max_drawdown=float(block.get("maximum_hourly_drawdown") or 0.0),
        worst_day=float(block.get("worst_day_return") or 0.0),
        max_abs_exposure=float(block.get("maximum_absolute_net_exposure") or 0.0),
        realized_beta=float(block.get("market_beta") or 0.0),
    )


def witness_passed(scenarios: dict[str, dict], *, numerical_status=None) -> dict:
    """Both cost scenarios must clear every development obligation; report WHICH did not.

    V64-A1/field law (adversarial pass-1 F2): the certificate's bar is the GRADER'S OWN verdict —
    `numerical_status == "passed"`, the same field the IS round uses (qualification integrates both
    cost scenarios' generalization summaries, all predeclared host stresses, and the regime law
    into it). The per-scenario subset (folds, phase gate, account survival, generalization status)
    is kept as diagnostics so a failing witness shows where, but it never overrides the summary.
    """
    failed = [
        sc
        for sc, v in scenarios.items()
        if not (
            v["folds_all_passed"]
            and (not v.get("phase_gate_binding", True) or v["phase_gate_status"] == "passed")
            and v["account_alive"]
            and v.get("generalization_status") == "passed"
        )
    ]
    grader_ok = numerical_status == "passed"
    return dict(
        passed=bool(scenarios) and not failed and grader_ok,
        failing_scenarios=failed,
        numerical_status_ok=grader_ok,
    )


def _review_witness(store, design: dict, source: str, configuration: dict) -> list:
    """Kit-law admission for the witness: the SAME review a participant submission faces.

    V64 adversarial pass-1 F6: the participant route (service) reviews the source against
    symbols exposed up to one hour before the development window AND runs a second review over
    the configuration repr, so ticker-shaped strings cannot hide in parameters. A certificate
    that only reviews the source would call a book KIT-LEGAL that the field then refuses.
    """
    from crypto_trade.tournament.v9.source_review import review as source_review

    try:
        exposed = frozenset(
            store.exposed_symbols(
                pd.Timestamp(design["calendar"]["training"]["end"])
                - pd.Timedelta(hours=1)
            )
        )
    except Exception:  # noqa: BLE001 - fake stores in unit paths simply carry no symbols
        try:
            exposed = frozenset(store.symbols)
        except Exception:  # noqa: BLE001
            exposed = frozenset()
    findings = list(source_review(source, sdk_package="t62sdk", asset_names=exposed))
    findings += list(source_review("PARAMETERS = " + repr(configuration), asset_names=exposed))
    return [getattr(f, "kind", str(f)) for f in findings]


def _brief(row: dict) -> dict:
    """Certificate-visible witness summary: the grader verdicts without the full fold tables."""
    return {
        key: value
        for key, value in row.items()
        if key not in ("scenarios", "configuration")
    } | {
        "scenarios_summary": {
            sc: dict(
                passed=bool(v["folds_all_passed"]
                           and (not v.get("phase_gate_binding", True)
                                or v["phase_gate_status"] == "passed")
                           and v["account_alive"]
                           and v.get("generalization_status") == "passed"),
                phase_gate_status=v["phase_gate_status"],
                phase_gate_failures=v["phase_gate_failures"],
                folds_all_passed=v["folds_all_passed"],
                generalization_status=v.get("generalization_status"),
                generalization_failed_checks=v.get("generalization_failed_checks", []),
                account_alive=v["account_alive"],
            )
            for sc, v in (row.get("scenarios") or {}).items()
        }
    }


def feasibility_report(
    design: dict,
    store,
    *,
    phases: tuple = ("development",),
    work_root=None,
    cpus: tuple | None = None,
    evaluate=None,
) -> dict:
    """I1 certificate for a design, by ENGINE REPLAY of legal witnesses. Read-only vs the store.

    ``evaluate`` is the test injection point (signature ``evaluate(source_path, configuration,
    root, sleeve_family, phase) -> report``); production runs qualification.evaluate_numerical on
    a kit exported from this design with the real coupled engine, costs and funding. The design
    must be the freeze-draft (state="frozen"): the actual-executed path validates the frozen law,
    and the certificate digest binding then covers exactly the design that will be released.
    """

    if cpus is None:
        cpus = tuple(design["runtime"]["cpu_ids"])
    unknown = [p for p in phases if p not in design["calendar"] or p == "training"]
    if unknown:
        raise ValueError(f"phases outside the frozen evaluation calendar: {unknown}")
    if evaluate is None and work_root is None:
        raise ValueError("engine feasibility replay needs a work_root for kit+reports")

    classification = (
        "synthetic"
        if design["data"]["evidence_class"] == "synthetic"
        else "actual_executed"
    )

    if evaluate is None:
        work_root = Path(work_root)
        work_root.mkdir(parents=True, exist_ok=True)
        kit_dir = work_root / "kit"
        shutil.rmtree(kit_dir, ignore_errors=True)
        from .export import export_kit

        # A real (sealed-generation) replay exports a non-synthetic kit under an organizer root and
        # is bound to the frozen design; a synthetic-root replay uses the temp-tree scratch path.
        # The flag MUST mirror `classification` or private_root() refuses one of kit_dir/replay root.
        export_kit(kit_dir, design=design, synthetic=classification == "synthetic")

        def evaluate(source_path, configuration, root, sleeve_family, phase):
            from dataclasses import replace as _replace

            from crypto_trade.tournament.v9.broker import WorkerSpec

            from .policy import engine_policy
            from .qualification import evaluate_numerical
            from .runtime import ROOT

            worker = WorkerSpec(
                ROOT / ".venv/bin/python", kit_dir, "plain", cpus=tuple(cpus),
                configuration=configuration, sdk_package="t62sdk",
            )
            return evaluate_numerical(
                str(source_path), store, design=design,
                worker=_replace(worker, configuration=configuration),
                root=root, configuration=configuration,
                classification=classification, phase=phase, policy=engine_policy(design),
                run_stresses=True, sleeve_family=sleeve_family,
            )

    results: dict = {}
    for phase in phases:
        per: dict = {}
        for name, witness in WITNESS_SOURCES.items():
            configuration = dict(witness["configuration"])
            review_findings = _review_witness(store, design, WITNESS_SOURCE, configuration)
            root = None
            source_path = None
            if work_root is not None:
                root = Path(work_root) / "replay" / phase / name
                shutil.rmtree(root, ignore_errors=True)
                # evaluate_numerical demands a FRESH (empty) receipt root — the lane lives beside it,
                # not inside it, and is rewritten per witness.
                lane = Path(work_root) / "lanes" / phase / name
                shutil.rmtree(lane, ignore_errors=True)
                lane.mkdir(parents=True, exist_ok=True)
                source_path = lane / "strategy.py"
                source_path.write_text(WITNESS_SOURCE)
            report = evaluate(source_path, configuration, root, witness["family"], phase)
            # evaluate_numerical already persists + seals root/report.json (0o400, identity-
            # digested); rewriting it here would clobber an immutable receipt. The returned
            # dict feeds the verdict; the disk record is the sealed one.
            scenarios = {
                sc: _scenario_verdict((report.get("scenarios") or {}).get(sc) or {}, phase)
                for sc in SCENARIOS
            }
            numerical_status = report.get("numerical_status")
            verdict = witness_passed(scenarios, numerical_status=numerical_status)
            primary = scenarios.get("cost-1.0") or next(iter(scenarios.values()), {})
            row: dict = dict(
                family=witness["family"],
                configuration=configuration,
                source_review_passed=not review_findings,
                source_review_findings=review_findings[:8],
                passed=bool(verdict["passed"] and not review_findings),
                failing_scenarios=verdict["failing_scenarios"],
                numerical_status=numerical_status,
                stress_statuses={
                    sid: (blk or {}).get("status", "missing")
                    for sid, blk in (report.get("stresses") or {}).items()
                },
                obligations=dict(
                    folds=bool(primary.get("folds_all_passed")),
                    phase_gate=primary.get("phase_gate_status") == "passed",
                    accounts=bool(primary.get("account_alive")),
                    generalization=all(
                        v.get("generalization_status") == "passed" for v in scenarios.values()
                    ),
                    grader=numerical_status == "passed",
                    source_review=not review_findings,
                ),
                scorecard_status=primary.get("scorecard_status"),
                scorecard_failures=primary.get("phase_gate_failures") or [],
                sign_status=primary.get("sign_status"),
                positive_fraction=primary.get("positive_fraction"),
                rally_capture_max=primary.get("rally_capture_max"),
                max_drawdown=round(primary.get("max_drawdown", 0.0), 6),
                worst_day=round(primary.get("worst_day", 0.0), 6),
                max_abs_exposure=round(primary.get("max_abs_exposure", 0.0), 6),
                realized_beta=round(primary.get("realized_beta", 0.0), 4),
                net_return=round(primary.get("net_return", 0.0), 6),
                sharpe=round(primary.get("sharpe", 0.0), 4),
                scenarios=scenarios,
            )
            # V64 adversarial pass-1 F3: the certificate must not be a self-attestation. Bind
            # every witness row to its sealed replay artifact so verify_certificate can walk the
            # digest chain instead of trusting the row.
            if root is not None and work_root is not None:
                receipt = Path(root) / "report.json"
                if receipt.is_file():
                    row["report_rel"] = str(receipt.relative_to(Path(work_root)))
                    row["report_sha256"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
                    row["report_identity"] = report.get("identity")
            per[name] = row
        results[phase] = per

    dev = results.get("development") or {}
    passing = sorted(n for n, r in dev.items() if r["passed"])
    # The ≥2 bar counts LEGAL witnesses only; a degeneracy sneaking through would corrupt the
    # count, but nontrivial=False already blocks certification independently.
    legal_passing = [n for n in passing if n not in DEGENERACY_WITNESSES]
    flat, zero = dev.get("flat_cash"), dev.get("near_zero")
    # B8: the law must REJECT nothingness and the near-zero degeneracy — the two trivial fixed
    # points an empty obligation set would let through.
    nontrivial = bool(flat) and bool(zero) and not flat["passed"] and not zero["passed"]

    windows = None
    try:
        basket = regime_evaluation.basket_daily_equity(store)
        period = design["calendar"]["development"]
        sel = basket.loc[(basket.index >= pd.Timestamp(period["start"]))
                         & (basket.index < pd.Timestamp(period["end"]))]
        windows = [
            dict(start=str(w.start)[:10], end=str(w.end)[:10], regime=w.regime)
            for w in regime_evaluation.classify_from_design(sel / sel.iloc[0], design)
        ]
    except Exception:  # noqa: BLE001 - disclosure only; the verdict never depends on it
        windows = None

    return dict(
        schema="v64.feasibility.engine-1",
        engine_replay=True,
        generated_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        design_digest=design_digest(design),
        generation=design["data"]["identity"],
        evidence_class="organizer_side_feasibility",
        participant_visible=False,
        criterion_phase="development",
        classification=classification,
        phases=list(phases),
        # F3: the replay tree this certificate was generated from; verify_certificate walks the
        # sealed receipts under it. None only for injected unit paths (require_artifacts=False).
        # Pass-2 F6: stored ABSOLUTE — a CWD-relative work_root made the freeze verdict depend
        # on where the checker happened to run.
        work_root=(
            str(Path(work_root).resolve()) if work_root is not None else None
        ),
        # Pass-2 (task1 F2): the certificate is bound to the grading code that produced it.
        implementation_identity=_implementation_identity_safe(),
        risk_budget=dataclasses.asdict(regime_evaluation.risk_budget_from_design(design)),
        windows=windows,
        books={
            phase: {n: _brief(r) for n, r in per.items()}
            for phase, per in results.items()
        },
        development_passing_books=passing,
        feasible=len(legal_passing) >= 2,
        legal_passing_count=len(legal_passing),
        nontrivial=nontrivial,
    )


def _implementation_identity_safe():
    """Bind the certificate to the grading code that produced it (pass-2 task1 F2). Unit paths
    with fake modules simply carry None and the verifier's live comparison is skipped."""
    try:
        from crypto_trade.tournament.v64.qualification import implementation_identity

        return implementation_identity()
    except Exception:  # noqa: BLE001
        return None


def _finite(v):
    """Strict numeric gate: bool/str/None/NaN/inf are NOT measurements — a law must not coerce
    them into passing (adversarial pass-2 F5) and must never crash on them either."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except Exception:  # noqa: BLE001
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _epoch(value) -> float | None:
    """ISO-8601 string/.Timestamp -> epoch seconds; None on anything unparseable.

    V64 spine advisory re-derivation compares the receipt's own window end to the live
    training.end. Mixed 'Z'/'+00:00' spellings make lexicographic comparison unsafe, so both
    sides are parsed. Unparseable => None => the demotion cannot apply (fail-closed: the two
    absolute-profit fold checks stay FULLY binding).
    """
    if value is None:
        return None
    try:
        import datetime as _dt

        text = str(value).strip().replace("Z", "+00:00")
        stamp = _dt.datetime.fromisoformat(text)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=_dt.timezone.utc)
        return stamp.timestamp()
    except Exception:  # noqa: BLE001
        return None


def _derive_artifact_verdict(artifact: dict, design: dict) -> bool:
    """Independent re-derivation of a witness's pass verdict from the receipt BODY only.

    V64 adversarial pass-2 F2: the artifact law was an unkeyed mirror — it compared recorded
    strings against each other. Receipts are content-digestible, so an attacker who can write
    the file can recompute its own identity; only a verdict recomputed from the numbers using
    the LIVE design thresholds anchors the certificate. Checks, in order:
      - numerical_status is the string 'passed' and every scenario's generalization agrees;
      - every design-declared fold block is PRESENT (a receipt that deletes the crisis folds
        to vacate the wall fails here — pass-2 F3);
      - development phase gates passed and the account survived, per scenario;
      - crisis folds: gates passed, finite net within the per-fold loss budget, DD within
        budget, and the WHOLE crisis set compounded within its budget (pass-2 F4: a book that
        bleeds -1.49% in every collapse fold is not resilient — no averaging escape, both
        ways);
      - positive-fold fraction recomputed from the receipt's own fold nets, not trusted.

    V64 SPINE (wall geography): two absolute-profit fold checks — positive-fold cadence and
    the bear-fold mean-Sharpe/DD wall — carry no authority on a replay window that never
    crosses the wall. The verifier does NOT trust the receipt's advisory stamp: it RE-DERIVES
    the demotion from the live design (development == training) and the receipt's own window
    (development-phase end_exclusive <= live training.end), then RE-CHECKS each advisory value
    against recomputed fold numbers. A stamp that lies, overreaches, or tries to demote another
    key fails re-derivation. On legacy calendars or sealed-crossing windows the stamp is void.
    """
    if artifact.get("numerical_status") != "passed":
        return False
    thresholds = (design.get("evaluation") or {}).get("thresholds") or {}
    declared = [f.get("id") for f in (design.get("evaluation") or {}).get("folds") or []]
    crisis_ids = thresholds.get("crisis_fold_ids") or []
    crisis_dd = _finite(thresholds.get("crisis_fold_maximum_drawdown", 0.10))
    crisis_loss = _finite(thresholds.get("crisis_fold_maximum_loss"))
    crisis_set_loss = _finite(thresholds.get("crisis_set_maximum_loss"))
    if crisis_ids and (crisis_loss is None or crisis_set_loss is None or crisis_dd is None):
        return False
    min_pos_frac = _finite(thresholds.get("minimum_positive_fold_fraction", 0.625))
    min_pos_frac_stress = _finite(
        thresholds.get("minimum_positive_fold_fraction_stress", min_pos_frac)
    )
    scenarios = artifact.get("scenarios")
    if not isinstance(scenarios, dict) or not scenarios:
        return False
    for block in scenarios.values():
        if not isinstance(block, dict):
            return False
        if (block.get("generalization") or {}).get("status") != "passed":
            return False
        if block.get("account_halted") or block.get("account_ruined") or block.get("operational_halt"):
            return False
        # V64 wall geography: with development == training the phase gate is process-only
        # in the grader, so the certificate mirror must not demand it either — otherwise a
        # lawful witness fails re-derivation that the live grader passed.
        _cal = design.get("calendar") or {}
        if _cal.get("development") != _cal.get("training"):
            phase_gate = ((block.get("phases") or {}).get("development") or {}).get("gates") or {}
            if phase_gate.get("status") != "passed":
                return False
        folds = block.get("folds") or {}
        if not set(declared) <= set(folds):
            return False
        nets = [_finite((folds.get(fid) or {}).get("net_return")) for fid in declared]
        net_values = [n for n in nets if n is not None]
        if len(net_values) != len(nets):
            return False
        positive = sum(1 for n in net_values if n > 0)
        # V64-B: cost-aware floor — a doubled-cost scenario is judged against the stress floor,
        # exactly like the grader that produced the receipt.
        _blk_mult = _finite(block.get("cost_multiplier")) or 1.0
        _blk_floor = min_pos_frac_stress if _blk_mult > 1.0 + 1e-9 else min_pos_frac
        # --- V64 SPINE: re-derived advisory demotion (never trusted from the stamp alone) ---
        # The two absolute-profit fold checks bind only where the replay crosses the wall. The
        # scope comes from the LIVE design + the receipt's own window; each claimed advisory
        # value is RECOMPUTED from the receipt's fold numbers. Out-of-scope stamps, unknown
        # keys, or lying values fail the whole derivation (fail-closed: an unusable window
        # keeps the checks fully binding).
        _adv_claimed = (block.get("generalization") or {}).get("advisory_checks")
        _bound_adv: set[str] = set()
        _wall_geo = bool(_cal.get("development")) and _cal.get("development") == _cal.get("training")
        # The replay window's end: the artifact-level period is exactly the `end` the live
        # grader graded against; fall back to the development phase block's own period.
        # ('end_exclusive' in these receipts is a BOOLEAN flag, not a date.)
        _dev_end = _epoch((artifact.get("period") or {}).get("end"))
        if _dev_end is None:
            _dev_end = _epoch(
                (((block.get("phases") or {}).get("development") or {}).get("period") or {}).get("end")
            )
        _wall_end = _epoch((_cal.get("training") or {}).get("end"))
        _never_crosses = _dev_end is not None and _wall_end is not None and _dev_end <= _wall_end
        if _adv_claimed and not isinstance(_adv_claimed, dict):
            return False
        if _adv_claimed and not (_wall_geo and _never_crosses):
            return False  # a stamp outside the spine's scope is a tampering signal
        for _k, _v in (_adv_claimed or {}).items():
            if _k == "positive_fold_fraction":
                if _blk_floor is None:
                    return False
                _recomputed = (positive / max(1, len(net_values))) + 1e-12 >= float(_blk_floor)
            elif _k == "bear_fold_resilience":
                _bear_ids = [
                    fid for fid in (thresholds.get("bear_fold_ids") or [])
                    if fid not in set(crisis_ids)
                ]
                _bs = [(folds.get(fid) or {}) for fid in _bear_ids]
                if _bs:
                    _dds = [_finite(b.get("maximum_hourly_drawdown")) for b in _bs]
                    _shs = [_finite(b.get("net_sharpe")) for b in _bs]
                    if any(d is None for d in _dds) or any(s is None for s in _shs):
                        _recomputed = False
                    else:
                        _recomputed = bool(
                            all(d <= float(thresholds.get("maximum_bear_fold_drawdown", 0.10))
                                for d in _dds)
                            and (sum(_shs) / len(_shs))
                            >= float(thresholds.get("minimum_bear_fold_mean_sharpe", 0.0))
                        )
                else:
                    _recomputed = True
            else:
                return False  # advisory may never cover another key
            if bool(_v) != bool(_recomputed):
                return False
            _bound_adv.add(_k)
        if _blk_floor is not None and "positive_fold_fraction" not in _bound_adv:
            if (positive / max(1, len(net_values))) + 1e-12 < float(_blk_floor):
                return False
        if crisis_ids:
            if crisis_loss is None or crisis_set_loss is None or crisis_dd is None:
                return False
            loss_f, set_f, dd_f = float(crisis_loss), float(crisis_set_loss), float(crisis_dd)
            prod = 1.0
            for fid in crisis_ids:
                fb = folds.get(fid) or {}
                if ((fb.get("gates") or {}).get("status") != "passed"):
                    return False
                net = _finite(fb.get("net_return"))
                dd = _finite(fb.get("maximum_hourly_drawdown"))
                if net is None or dd is None or float(net) < -loss_f or float(dd) > dd_f:
                    return False
                prod *= 1.0 + float(net)
            if prod - 1.0 < -set_f:
                return False
        # generalization.checks must be all-True booleans, never truthy strings (pass-2 F3) —
        # except the spine-demoted keys whose recomputed values were verified above.
        gchecks = (block.get("generalization") or {}).get("checks")
        if not isinstance(gchecks, dict) or not gchecks or not all(
            v is True for k, v in gchecks.items() if k not in _bound_adv
        ):
            return False
        if not set(_bound_adv) <= set(gchecks):
            return False
    return True


def _verify_witness_artifact(row: dict, cert_path: Path, work_root, design: dict,
                             *, expect_passed: bool) -> str | None:
    """Walk one witness row back to its sealed replay receipt. Returns a problem string or None.

    V64 adversarial pass-1 F3 + pass-2 F1/F2: the row's claims are never trusted. The receipt
    must live under the certificate's (absolute) work_root, hash and self-digest close, bind to
    THIS design digest and sealed generation in its own binding block, and the pass verdict is
    RE-DERIVED from the receipt body with the live thresholds — `row["passed"]` that disagrees
    with the artifact's own numbers is a forgery, full stop.
    """
    from crypto_trade.tournament.v9.artifacts import digest

    rel = row.get("report_rel")
    recorded_sha = row.get("report_sha256")
    recorded_identity = row.get("report_identity")
    if not (rel and recorded_sha and recorded_identity):
        return "row_missing_artifact_binding"
    if Path(str(rel)).is_absolute() or ".." in Path(str(rel)).parts:
        return "artifact_path_escapes_work_root"
    if not work_root:
        return "certificate_without_work_root"
    root = Path(str(work_root)).resolve()
    path = (root / str(rel)).resolve()
    if not path.is_relative_to(root):
        return "artifact_path_escapes_work_root"
    if not path.is_file():
        return "artifact_not_on_disk"
    st = path.stat()
    # Pass-2 F2b: production receipts are sealed 0o400 by the replay writer (no write bits at
    # all). Any writable receipt file was not written by the seal path.
    if st.st_mode & 0o222:
        return "artifact_unsealed"
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != recorded_sha:
        return "artifact_sha256_mismatch"
    try:
        artifact = json.loads(raw)
    except Exception:  # noqa: BLE001
        return "artifact_unreadable"
    if artifact.get("identity") != recorded_identity:
        return "artifact_identity_mismatch"
    body = dict(artifact)
    body.pop("identity")
    if digest(body) != recorded_identity:
        return "artifact_digest_chain_broken"
    if artifact.get("phase") != "development":
        return "artifact_phase_not_development"
    binding = artifact.get("binding") or {}
    if design is not None:
        if binding.get("design") != design_digest(design):
            return "artifact_binding_design_mismatch"
        gen = (design.get("data") or {}).get("identity")
        if gen and binding.get("data") != gen:
            return "artifact_binding_generation_mismatch"
    derived = _derive_artifact_verdict(artifact, design or {})
    claimed = artifact.get("numerical_status") == "passed"
    if derived != claimed:
        return "artifact_body_contradicts_own_status"
    if bool(row.get("passed")) != derived:
        return "row_passed_flag_not_reproducible_from_artifact"
    if row.get("passed") and row.get("numerical_status") != "passed":
        return "row_status_contradicts_pass_flag"
    if expect_passed is not bool(derived):
        return "row_verdict_disagrees_with_certificate_expectation"
    return None


def verify_certificate(design: dict, cert_path, *, require_artifacts: bool = True) -> dict:
    """check_edition/launch gate: the feasibility certificate must be present, schema-valid,
    bound to THIS exact design, feasible, nontrivial, and internally consistent. A criteria freeze
    without a fresh certificate is the V58 failure mode this edition exists to prevent.

    V64-A1: the certificate must additionally be ENGINE REPLAY (the V61 toy path is deleted law),
    and every passing witness must have passed the participant AST source review."""
    path = Path(cert_path)
    if not path.is_file():
        return dict(ok=False, problems=["certificate_missing"], path=str(path))
    try:
        cert = json.loads(path.read_text())
    except Exception as exc:  # noqa: BLE001
        return dict(ok=False, problems=[f"certificate_unreadable:{exc}"], path=str(path))
    problems = []
    if cert.get("schema") != "v64.feasibility.engine-1":
        problems.append("schema")
    if cert.get("engine_replay") is not True:
        problems.append("certificate_is_not_engine_replay")
    if cert.get("design_digest") != design_digest(design):
        problems.append("digest_not_bound_to_this_design")
    # B8: the certificate must be self-describing as organizer-side and bound to the exact
    # sealed generation and the design's own risk budget — not a hand-written attestation.
    if cert.get("participant_visible") is not False:
        problems.append("certificate_not_organizer_side")
    if cert.get("evidence_class") != "organizer_side_feasibility":
        problems.append("wrong_evidence_class")
    if cert.get("criterion_phase") != "development":
        problems.append("criterion_phase_not_development")
    if design.get("data", {}).get("identity") and cert.get("generation") != design["data"]["identity"]:
        problems.append("generation_not_bound")
    live_budget = dataclasses.asdict(regime_evaluation.risk_budget_from_design(design))
    if cert.get("risk_budget") != live_budget:
        problems.append("risk_budget_not_bound_to_design")
    if not cert.get("feasible"):
        problems.append("not_feasible")
    if not cert.get("nontrivial"):
        problems.append("law_trivially_passable")
    dev = (cert.get("books") or {}).get("development") or {}
    # Pass-2 F2: rows must name declared witnesses, and no two rows may ride one receipt.
    if set(dev) - set(WITNESS_SOURCES) - set(DEGENERACY_WITNESSES):
        problems.append("certificate_row_not_a_witness")
    identities = [
        (r or {}).get("report_identity") for r in dev.values() if (r or {}).get("report_identity")
    ]
    if len(identities) != len(set(identities)):
        problems.append("artifact_identity_reused_across_rows")
    for required in DEGENERACY_WITNESSES:
        if required not in dev:
            problems.append(f"degeneracy_row_absent:{required}")
    # Pass-2 (task1 F2): a certificate produced by superseded grading code cannot vouch for the
    # law as it will actually run. implementation_identity covers qualification/generalization/
    # regimes — exactly the modules whose edit invalidated run10 and the sweep.
    try:
        from crypto_trade.tournament.v64.qualification import implementation_identity
        live_identity = implementation_identity()
    except Exception:  # noqa: BLE001
        live_identity = None
    if live_identity is not None and cert.get("implementation_identity") != live_identity:
        problems.append("certificate_from_superseded_runtime")
    legal_passing = [
        n for n, r in dev.items() if r.get("passed") and n not in DEGENERACY_WITNESSES
    ]
    if len(legal_passing) < 2:
        problems.append(
            f"fewer_than_two_legal_witnesses_pass ({len(legal_passing)} of required 2)"
        )
    if (dev.get("flat_cash") or {}).get("passed"):
        problems.append("flat_cash_passes_the_law")
    if (dev.get("near_zero") or {}).get("passed"):
        problems.append("near_zero_degeneracy_passes_the_law")
    for name, row in dev.items():
        if row.get("passed") and row.get("source_review_passed") is not True:
            problems.append(f"witness_failed_ast_review:{name}")
    if require_artifacts:
        # F3 (pass-1) + pass-2 F1/F2: every witness row — passing OR failing — is checked
        # against its sealed receipt, and the verdict is RE-DERIVED from the receipt body with
        # the live design thresholds. A row flag cannot open or close the gate on its own.
        work_root = cert.get("work_root")
        if work_root and not Path(str(work_root)).is_absolute():
            problems.append("certificate_work_root_not_absolute")
        for name, row in dev.items():
            if not row.get("report_rel"):
                problems.append(f"witness_row_unbound:{name}")
                continue
            problem = _verify_witness_artifact(
                row, path, work_root, design, expect_passed=bool(row.get("passed"))
            )
            if problem:
                kind = "degeneracy" if name in DEGENERACY_WITNESSES else "witness"
                problems.append(f"{kind}_artifact_unverified:{name}:{problem}")
            elif name in DEGENERACY_WITNESSES and row.get("passed"):
                problems.append(f"degeneracy_artifact_passed:{name}")
    return dict(
        ok=not problems,
        problems=problems,
        path=str(path),
        generated_utc=cert.get("generated_utc"),
        passing_books=sorted(n for n, r in dev.items() if r.get("passed")),
    )


def envelope_from_report(design: dict, report: dict) -> dict:
    """I5: the achievable envelope the round prompts publish. ONLY the frozen law constants —
    never tape numbers, never a reference-book identity, never the feasibility verdict. The
    certificate itself (organizer-side state) keeps the demonstrations; prompts do not."""
    budget = regime_evaluation.risk_budget_from_design(design)
    return dict(
        max_net_exposure=budget.net_ceiling,
        max_beta=budget.beta_ceiling,
        rally_capture_required=budget.rally_vol_capture_fraction,
        rally_raw_capture_floor=budget.rally_min_raw_capture,
        rally_windows_required_fraction=budget.rally_min_window_fraction,
        rally_hard_loss_floor=budget.rally_max_loss,
        min_vol_footprint=budget.min_vol_footprint,
        chop_alpha_tolerance=budget.chop_alpha_tolerance,
        chop_absolute_floor=budget.chop_max_loss,
        crash_dd_limit=budget.crash_max_drawdown,
        crash_worst_day_limit=budget.crash_worst_day,
    )
