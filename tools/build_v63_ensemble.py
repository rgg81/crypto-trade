"""Build a self-contained V63 coupled multi-family ensemble strategy with portfolio drawdown throttle.

Reads each leg's exact frozen ``strategy.py`` and ``configuration.json`` (from ``simple/<team>-r<n>/``
before holdout OR from ``catchup/<team>/lane/``) and emits a single self-contained ``strategy.py``
+ ``configuration.json`` that executes cleanly inside the isolated ``bwrap`` V63 worker:
- Each leg runs verbatim inside its own isolated function scope (no ``exec``/``eval``).
- Each leg receives its own isolated ``previous_book`` via ``_LegContextProxy``.
- Netted combined weights are scaled by the Stage-2 causal portfolio drawdown throttle
  (``drawdown_risk_scale(ctx.account, soft_dd=0.04, hard_dd=0.08, min_scale=0.25)``) and projected
  onto strict ``|net| <= 0.45``, ``|net|/gross <= 0.45``, and ``ctx.limits``.

    python tools/build_v63_ensemble.py --release <release> --legs team-01:1,team-02:1,team-03:1 --name ensemble-stage2
"""

from __future__ import annotations

import argparse
import hashlib
import json
import textwrap
from pathlib import Path


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _strip_future_import(source: str) -> str:
    return "\n".join(
        line for line in source.splitlines() if line.strip() != "from __future__ import annotations"
    ).rstrip() + "\n"


def render_ensemble_source(
    legs: list[dict],
    *,
    name: str,
    release_identity: str,
) -> str:
    """Emit a self-contained V63 strategy.py combining frozen legs with Stage-2 portfolio DD throttle."""

    header_lines = [
        f'"""V63 coupled multi-family ensemble ({name}) with portfolio drawdown throttle.',
        "",
        f"release_identity: {release_identity}",
        "legs:",
    ]
    for leg in legs:
        w = float(leg.get("weight", 1.0 / len(legs)))
        header_lines.append(
            f"  - {leg['team']} ({leg['round']}, {leg['family']}, w={w:.4f}): "
            f"source_sha256={leg['source_sha256'][:16]} config_sha256={leg['config_sha256'][:16]}"
        )
    header_lines += [
        "",
        "Each leg executes its verbatim frozen strategy code in an isolated closure scope with its",
        "own previous_book history; Books are combined with frozen weights, netted per symbol,",
        "throttled by causal account drawdown_risk_scale(ctx.account), and projected onto ctx.limits.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "import math",
        "",
        "import numpy as np",
        "import pandas as pd",
        "",
        "from t62sdk import Book, Position",
        "",
        "",
        "def _drawdown_risk_scale(account, *, soft_dd: float = 0.04, hard_dd: float = 0.08, min_scale: float = 0.25) -> float:",
        "    if account is None:",
        "        return 1.0",
        "    if bool(account.halted):",
        "        return 0.0",
        "    eq_f = float(account.equity)",
        "    hw_f = float(account.high_water)",
        "    dd = max(0.0, 1.0 - eq_f / hw_f) if (math.isfinite(eq_f) and math.isfinite(hw_f) and hw_f > 0.0) else 0.0",
        "    lo = max(0.0, float(min_scale))",
        "    if dd <= soft_dd:",
        "        return 1.0",
        "    if dd >= hard_dd or hard_dd <= soft_dd:",
        "        return lo",
        "    frac = (dd - soft_dd) / (hard_dd - soft_dd)",
        "    return float(max(lo, min(1.0, 1.0 - frac * (1.0 - lo))))",
        "",
        "",
        "def _enforce_exposure_limits(",
        "    weights: pd.Series,",
        "    limits,",
        "    *,",
        "    max_abs_net: float = 0.45,",
        "    max_net_ratio: float = 0.45,",
        "    min_breadth: float = 12.5,",
        "    max_share: float = 0.22,",
        ") -> pd.Series:",
        "    w = pd.Series(weights, dtype=float).replace([np.inf, -np.inf], np.nan).fillna(0.0)",
        "    min_w = max(float(limits.min_abs_weight), 1e-6)",
        "    w = w[w.abs() >= min_w]",
        "    if w.empty:",
        "        return pd.Series(dtype=float)",
        "    max_pos = int(limits.max_positions)",
        "    if len(w) > max_pos:",
        "        w = w.loc[w.abs().nlargest(max_pos).index]",
        "    max_gross = float(limits.gross) * 0.999",
        "    max_w = float(limits.max_abs_weight) * 0.995",
        "    ratio_mult = (1.0 + max_net_ratio) / max(1e-6, 1.0 - max_net_ratio)",
        "",
        "    def _cap_net(series: pd.Series) -> pd.Series:",
        "        out = series.copy()",
        "        for _ in range(4):",
        "            gross = float(out.abs().sum())",
        "            if gross <= 1e-12:",
        "                return pd.Series(dtype=float)",
        "            net = float(out.sum())",
        "            pos = out > 0.0",
        "            neg = out < 0.0",
        "            ls = float(out[pos].sum())",
        "            ss = float((-out[neg]).sum())",
        "            if net > 0.0:",
        "                target_l = min(ls, ss + max_abs_net, ss * ratio_mult)",
        "                if ls > 0.0 and target_l < ls:",
        "                    out.loc[pos] = out.loc[pos] * max(0.0, target_l / ls)",
        "            elif net < 0.0:",
        "                target_s = min(ss, ls + max_abs_net, ls * ratio_mult)",
        "                if ss > 0.0 and target_s < ss:",
        "                    out.loc[neg] = out.loc[neg] * max(0.0, target_s / ss)",
        "            g2 = float(out.abs().sum())",
        "            n2 = abs(float(out.sum()))",
        "            if n2 <= max_abs_net + 1e-9 and (g2 <= 1e-12 or n2 / g2 <= max_net_ratio + 1e-9):",
        "                break",
        "        return out",
        "",
        "    w = _cap_net(w)",
        "    if w.empty:",
        "        return pd.Series(dtype=float)",
        "    eff_max_share = max(float(max_share), 1.0 / float(len(w)) + 1e-6)",
        "    eff_min_breadth = min(float(min_breadth), float(len(w)) * 0.99)",
        "    for _ in range(5):",
        "        g = float(w.abs().sum())",
        "        if g <= 1e-12:",
        "            return pd.Series(dtype=float)",
        "        cap_i = min(max_w, eff_max_share * g)",
        "        w = w.clip(-cap_i, cap_i)",
        "        g = float(w.abs().sum())",
        "        if g <= 1e-12:",
        "            return pd.Series(dtype=float)",
        "        shares = (w.abs() / g).to_numpy(dtype=float)",
        "        breadth = float(1.0 / np.sum(shares ** 2))",
        "        if breadth >= eff_min_breadth and float(np.max(shares)) <= eff_max_share + 0.005:",
        "            break",
        "        eq_w = (np.sign(w) * (g / float(len(w)))).clip(-max_w, max_w)",
        "        w = 0.65 * w + 0.35 * eq_w",
        "    w = _cap_net(w)",
        "    if w.empty:",
        "        return pd.Series(dtype=float)",
        "    w = w.clip(-max_w, max_w)",
        "    g = float(w.abs().sum())",
        "    if g > max_gross and g > 0.0:",
        "        w = w * (max_gross / g)",
        "    return w[w.abs() >= min_w]",
        "",
        "",
        "class _LegContextProxy:",
        '    """Explicitly forward WeekContext while giving each leg its own isolated previous_book."""',
        "",
        '    __slots__ = ("_ctx", "previous_book")',
        "",
        "    def __init__(self, ctx, previous_book):",
        "        self._ctx = ctx",
        "        self.previous_book = previous_book",
        "",
        "    @property",
        "    def decision_time(self):",
        "        return self._ctx.decision_time",
        "",
        "    @property",
        "    def universe(self):",
        "        return self._ctx.universe",
        "",
        "    @property",
        "    def account(self):",
        "        return self._ctx.account",
        "",
        "    @property",
        "    def limits(self):",
        "        return self._ctx.limits",
        "",
        "    def rng(self):",
        "        return self._ctx.rng()",
        "",
        "    def bars(self, field, *, hours, symbols=None):",
        "        return self._ctx.bars(field, hours=hours, symbols=symbols)",
        "",
        "    def funding(self, *, days, symbols=None):",
        "        return self._ctx.funding(days=days, symbols=symbols)",
        "",
        "    def open_interest(self, field, *, hours, symbols=None):",
        "        return self._ctx.open_interest(field, hours=hours, symbols=symbols)",
        "",
        "    def benchmark(self, role, field, *, hours):",
        "        return self._ctx.benchmark(role, field, hours=hours)",
        "",
        "    def membership_history(self, *, weeks):",
        "        return self._ctx.membership_history(weeks=weeks)",
        "",
        "    def notices(self):",
        "        return self._ctx.notices()",
        "",
        "",
    ]

    blocks = ["\n".join(header_lines)]
    loader_names = []
    for idx, leg in enumerate(legs):
        fn_name = f"_load_leg_{idx}_{leg['team'].replace('-', '_')}"
        loader_names.append((leg["team"], fn_name, float(leg.get("weight", 1.0 / len(legs)))))
        body = _strip_future_import(leg["source_text"])
        indented = textwrap.indent(body, "    ")
        blocks.append(
            f"def {fn_name}():\n"
            f"    # Verbatim frozen source for {leg['team']} ({leg['round']})\n"
            f"{indented}"
            f"    return build_strategy\n\n"
        )

    cfg_literal = json.dumps(
        {leg["team"]: leg["configuration"] for leg in legs},
        indent=4,
        sort_keys=True,
    )
    leg_tuples = ",\n        ".join(
        f"({team!r}, {fn_name}(), {weight!r})" for team, fn_name, weight in loader_names
    )

    footer = f'''
_FROZEN_LEG_CONFIGS = {cfg_literal}


def build_strategy(configuration: dict):
    leg_specs = [
        {leg_tuples}
    ]
    max_abs_net = float(configuration.get("max_abs_net", 0.45))
    max_net_ratio = float(configuration.get("max_net_ratio", 0.45))
    dd_cfg = configuration.get("portfolio_dd_throttle") or {{}}
    soft_dd = float(dd_cfg.get("soft_dd", 0.04))
    hard_dd = float(dd_cfg.get("hard_dd", 0.08))
    min_scale = float(dd_cfg.get("min_scale", 0.25))

    strategies = [
        (team, builder(dict(_FROZEN_LEG_CONFIGS[team])), float(weight))
        for team, builder, weight in leg_specs
    ]

    class CoupledV62Ensemble:
        def __init__(self):
            self._prev_books = {{team: None for team, _, _ in strategies}}

        def decide(self, ctx) -> Book:
            if ctx.account is not None and bool(ctx.account.halted):
                return Book(())

            combined_w: dict[str, float] = {{}}
            leg_stops_pos: dict[str, list[tuple[float, float]]] = {{}}
            leg_stops_neg: dict[str, list[tuple[float, float]]] = {{}}
            leg_stops_all: dict[str, list[tuple[float, float]]] = {{}}

            for team, strat, leg_weight in strategies:
                prev = self._prev_books[team]
                if prev is None and ctx.previous_book is not None:
                    prev = ctx.previous_book
                book = strat.decide(_LegContextProxy(ctx, prev))
                if book is not None and isinstance(book, Book):
                    self._prev_books[team] = book
                    for pos in book.positions:
                        sym = str(pos.symbol)
                        w = float(pos.weight) * leg_weight
                        st = float(pos.stop)
                        if not (math.isfinite(w) and math.isfinite(st)):
                            continue
                        combined_w[sym] = combined_w.get(sym, 0.0) + w
                        leg_stops_all.setdefault(sym, []).append((abs(w), st))
                        if w > 0.0:
                            leg_stops_pos.setdefault(sym, []).append((abs(w), st))
                        elif w < 0.0:
                            leg_stops_neg.setdefault(sym, []).append((abs(w), st))

            if not combined_w:
                return Book(())

            # Layer 2 Stage-2 portfolio equity-curve drawdown throttle
            dd_scale = _drawdown_risk_scale(
                ctx.account, soft_dd=soft_dd, hard_dd=hard_dd, min_scale=min_scale
            )
            if dd_scale <= 0.0:
                return Book(())

            scaled = pd.Series({{s: w * dd_scale for s, w in combined_w.items()}}, dtype=float)
            weights = _enforce_exposure_limits(
                scaled,
                ctx.limits,
                max_abs_net=max_abs_net,
                max_net_ratio=max_net_ratio,
                min_breadth=12.5,
                max_share=0.22,
            )
            if weights.empty:
                return Book(())

            min_stop = float(ctx.limits.min_stop)
            max_stop = float(ctx.limits.max_stop)
            default_stop = min(max_stop, max(min_stop, 0.10))

            positions = []
            for sym in sorted(weights.index):
                w = float(weights[sym])
                same_dir = leg_stops_pos.get(sym) if w > 0.0 else leg_stops_neg.get(sym)
                pairs = same_dir or leg_stops_all.get(sym) or []
                tot_aw = sum(aw for aw, _ in pairs)
                stop = sum(aw * st for aw, st in pairs) / tot_aw if tot_aw > 0.0 else default_stop
                stop = min(max_stop, max(min_stop, float(stop)))
                positions.append(Position(sym, w, stop))

            if not positions:
                return Book(())
            return Book(tuple(positions))

    return CoupledV62Ensemble()
'''
    blocks.append(footer.lstrip("\n"))
    return "".join(blocks)


def load_leg_from_release(release: Path, team: str, round_num: int | None = None) -> dict:
    """Resolve frozen source + config for one leg from simple/<team>-r<n> or catchup/<team>/lane."""
    if round_num is not None:
        rep_dir = release / "simple" / f"{team}-r{round_num}"
        rep = json.loads((rep_dir / "report.json").read_text())
        bundle_id = str(rep["bundle"])
        source_path = rep_dir / "bundles" / bundle_id / "strategy.py"
        cfg_raw = json.loads((rep_dir / "bundles" / f"{bundle_id}.json").read_text())["configuration"]
        config_bytes = (json.dumps(cfg_raw, indent=2, sort_keys=True) + "\n").encode("utf-8")
        round_label = f"r{round_num}"
    else:
        lane = release / "catchup" / team / "lane"
        source_path = lane / "strategy.py"
        config_path = lane / "configuration.json"
        cfg_raw = json.loads(config_path.read_text())
        config_bytes = config_path.read_bytes()
        round_label = "catchup"
    source_bytes = source_path.read_bytes()
    return dict(
        team=team,
        round=round_label,
        family=str(cfg_raw.get("family", "unknown")),
        source_text=source_bytes.decode("utf-8"),
        source_sha256=_sha256_bytes(source_bytes),
        configuration=cfg_raw,
        config_sha256=_sha256_bytes(config_bytes),
    )


def build_ensemble_lane(
    release: Path,
    legs: list[dict],
    *,
    name: str,
    out_lane: Path,
    max_abs_net: float = 0.45,
    max_net_ratio: float = 0.45,
    portfolio_dd_throttle: dict | None = None,
) -> Path:
    release_meta = json.loads((release / "release.json").read_text())
    out_lane.mkdir(parents=True, exist_ok=True)
    source = render_ensemble_source(
        legs, name=name, release_identity=str(release_meta.get("identity", ""))
    )
    (out_lane / "strategy.py").write_text(source, encoding="utf-8")
    dd_cfg = portfolio_dd_throttle or dict(soft_dd=0.04, hard_dd=0.08, min_scale=0.25)
    cfg = {
        "ensemble": name,
        "family": "ensemble",
        "legs": [
            {
                "team": leg["team"],
                "round": leg["round"],
                "family": leg["family"],
                "weight": round(float(leg.get("weight", 1.0 / len(legs))), 12),
                "source_sha256": leg["source_sha256"],
                "config_sha256": leg["config_sha256"],
            }
            for leg in legs
        ],
        "max_abs_net": max_abs_net,
        "max_net_ratio": max_net_ratio,
        "portfolio_dd_throttle": dd_cfg,
        "weighting": "equal",
    }
    (out_lane / "configuration.json").write_text(
        json.dumps(cfg, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return out_lane


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, type=Path)
    parser.add_argument("--legs", required=True, help="comma-separated team-XX:round or team-XX specs")
    parser.add_argument("--name", default="ensemble-stage2")
    parser.add_argument("--out-lane", type=Path, default=None)
    parser.add_argument("--max-abs-net", type=float, default=0.45)
    parser.add_argument("--max-net-ratio", type=float, default=0.45)
    args = parser.parse_args(argv)

    release = args.release.resolve()
    legs = []
    for token in args.legs.split(","):
        token = token.strip()
        if not token:
            continue
        if ":" in token:
            t, r = token.split(":", 1)
            team = t if t.startswith("team-") else f"team-{t.zfill(2)}"
            legs.append(load_leg_from_release(release, team, int(r)))
        else:
            team = token if token.startswith("team-") else f"team-{token.zfill(2)}"
            legs.append(load_leg_from_release(release, team, None))
    for leg in legs:
        leg["weight"] = 1.0 / len(legs)

    out_lane = args.out_lane or (release / "stage2" / args.name / "lane")
    build_ensemble_lane(
        release,
        legs,
        name=args.name,
        out_lane=out_lane,
        max_abs_net=args.max_abs_net,
        max_net_ratio=args.max_net_ratio,
    )
    print(f"built {args.name} -> {out_lane}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
