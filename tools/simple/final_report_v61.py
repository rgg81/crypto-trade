"""V61 Final Tournament Review: every team, family, round, signal test, holdout, catch-up, and regime score.

    python tools/simple/final_report_v61.py --release <release> [--out FILE]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from measure_v61 import summarise  # noqa: E402


def collect(release: Path):
    rounds = []
    for path in sorted((release / "simple").glob("team-*r*/report.json")):
        team, _, number = path.parent.name.rpartition("-r")
        try:
            summary = summarise(dict(json.loads(path.read_text()), root=str(path.parent)))
        except Exception as error:
            rounds.append(dict(team=team, round=int(number), error=str(error)[:160]))
            continue
        summary["team"] = team
        summary["round"] = int(number)
        meta_path = path.parent / "v61_meta.json"
        if meta_path.is_file():
            try:
                summary["v61_meta"] = json.loads(meta_path.read_text())
            except Exception:
                pass
        rounds.append(summary)
    return rounds


def render(release_path: str | Path, *, is_release_path: str | Path | None = None) -> str:
    from crypto_trade.tournament.v61 import templates

    release = Path(release_path).resolve()
    is_release = Path(is_release_path).resolve() if is_release_path else release
    meta = json.loads((release / "release.json").read_text())
    design = meta["design"]
    teams = [a["team"] for a in design["roster"]["assignments"]]
    families = templates.assign_families(teams)
    model_short = {
        a["team"]: ("opus" if "opus" in a["model"] else ("neon" if "neon" in a["model"] else a["model"][:8]))
        for a in design["roster"]["assignments"]
    }
    models = sorted({f"{a['provider']}/{a['model']}({a['reasoning_effort']})" for a in design["roster"]["assignments"]})
    rounds = collect(is_release)

    def show(value, scale=1.0, digits=2):
        return "   n/a" if value is None else f"{value * scale:>{digits + 4}.{digits}f}"

    lines = [
        "# Top 40 V61 Final Tournament Report",
        "",
        f"generated: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
        "## Edition Contract",
        "",
        f"    release identity      {meta.get('identity')}",
        f"    data generation       {meta['binding'].get('data')}",
        f"    implementation        {meta['binding'].get('implementation')}",
        f"    evidence class        {design['data'].get('evidence_class')}",
        f"    field models          {', '.join(models)}",
        f"    training              {design['calendar']['training']['start']} -> {design['calendar']['training']['end']} (exclusive)",
        f"    development           {design['calendar']['development']['start']} -> {design['calendar']['development']['end']} (exclusive)",
        f"    holdout               {design['calendar']['holdout']['start']} -> {design['calendar']['holdout']['end']} (exclusive)",
        f"    catchup               {design['calendar']['catchup']['start']} -> {design['calendar']['catchup']['end']} (exclusive)",
        f"    cost multipliers      {design['execution']['cost_multipliers']} (5 bps fee + 2.5 bps slip base)",
        f"    max tunable params    {design['generalization']['overfit_budget']['max_tunable_params']}",
        "",
        "## IS & Development Round Results (1x / 2x costs)",
        "",
        "    team     model  family                      rnd   Sh1x   Sh2x  dev1x  dev2x    dd%   vol%  gross  folds  wfReg  verdict",
    ]

    for row in rounds:
        fam = families.get(row["team"], "?")
        mod = model_short.get(row["team"], "?")
        if row.get("error"):
            lines.append(f"    {row['team']:8} {mod:6} {fam:27} {row['round']:>3}  unreadable: {row['error']}")
            continue
        full = row["full_path"]
        dev = row["development"]
        v2 = (row.get("views") or {}).get("cost-2.0") or {}
        dev2 = v2.get("development") or {}
        folds = row["folds"]
        wf = ((row.get("v61_meta") or {}).get("walk_forward") or {})
        wf_txt = "PASS" if wf.get("all_pass") else (f"F:{(wf.get('worst_regime') or '?')[:3]}" if wf else "n/a")
        verdict = "passes" if row.get("numerical_status") == "passed" else "failed"
        lines.append(
            f"    {row['team']:8} {mod:6} {fam:27} {row['round']:>3} "
            f"{show(full.get('net_sharpe'))} {show(v2.get('net_sharpe'))} "
            f"{show(dev.get('net_sharpe'))} {show(dev2.get('net_sharpe'))} "
            f"{show(full.get('account_drawdown'), 100.0)} "
            f"{show(full.get('annualized_volatility_fraction'), 100.0)} "
            f"{show(full.get('mean_gross_exposure'))} "
            f" {folds.get('positive', 0)}/{folds.get('count', 0):<3} {wf_txt:>5}  {verdict}"
        )

    lines += ["", "## Why a round failed", ""]
    any_fail = False
    for row in rounds:
        if row.get("error") or row.get("numerical_status") == "passed":
            continue
        any_fail = True
        checks = row.get("failures") or ["no check named"]
        lines.append(f"    {row['team']} r{row['round']}: {', '.join(checks)}")
    if not any_fail:
        lines.append("    every measured round cleared the book gates")

    # Organizer Signal Test
    deep_path = release / "deep-dive" / "candidates.json"
    deep = json.loads(deep_path.read_text()) if deep_path.is_file() else []
    lines += ["", "## Organizer Signal Test (Best Book per Team)", ""]
    if deep:
        lines.append(
            "    team     family                      rnd  gates  stress  bookSh ctrlSh   effect/day  annEff%  interval                        folds  ablation_verdict  basket_verdict"
        )
        for row in sorted(deep, key=lambda r: r.get("team", "")):
            fam = families.get(row.get("team", ""), row.get("family", "?"))
            if row.get("error"):
                lines.append(f"    {row['team']:8} {fam:27} {row['round']:>3}  ERROR: {row['error']}")
                continue
            lo, hi = row["interval"]
            bst = (row.get("basket_signal_test") or {}).get("verdict", "n/a")
            st_ok = "PASS" if row.get("stresses_passed") else ("FAIL" if row.get("stresses_passed") is False else "n/a")
            lines.append(
                f"    {row['team']:8} {fam:27} {row['round']:>3}  "
                f"{'PASS' if row.get('book_gates_passed') else 'FAIL':5}  {st_ok:6} "
                f"{show(row.get('book_sharpe'))} {show(row.get('control_sharpe'))} "
                f" {row['pooled_effect']:+.3e} {row['pooled_effect']*36500:+7.2f}%  "
                f"[{lo:+.2e}, {hi:+.2e}]  {row['positive_fraction']:5.0%}  "
                f"{str(row['verdict']):16}  {bst}"
            )
    else:
        lines.append("    not run yet")

    # Unseen Holdout & Catch-up
    for phase in ("holdout", "catchup"):
        p_path = release / phase / "field.json"
        rows_p = json.loads(p_path.read_text()) if p_path.is_file() else []
        lines += ["", f"## Sealed {phase.title()} Results ({design['calendar'][phase]['start']} -> {design['calendar'][phase]['end']})", ""]
        if rows_p:
            lines.append(
                f"    team             model  family                      rnd   devSh  {phase[:4]}1x  {phase[:4]}2x   ret1x%     dd%   beta  regimes  phase_gates"
            )
            for row in sorted(rows_p, key=lambda r: -(r.get("sharpe") if r.get("sharpe") is not None else -99)):
                fam = families.get(row["team"], row.get("family", "?"))
                mod = model_short.get(row["team"], "mix" if row["team"].startswith("ensemble") else "?")
                if row.get("error"):
                    lines.append(f"    {row['team']:16} {mod:6} {fam:27} {str(row.get('round', '-')):>3}  ERROR: {row['error']}")
                    continue
                reg = row.get("regimes")
                reg_txt = "n/a" if not isinstance(reg, dict) else ("PASS" if reg.get("passed") else "FAIL")
                pg = ", ".join(row.get("phase_gates") or []) or "clear"
                lines.append(
                    f"    {row['team']:16} {mod:6} {fam:27} {str(row.get('round', '-')):>3} "
                    f"{show(row.get('development_sharpe'))} {show(row.get('sharpe'))} {show(row.get('sharpe_2x'))} "
                    f"{show(row.get('return_'), 100.0)}% {show(row.get('drawdown'), 100.0)}% "
                    f"{show(row.get('beta'))}  {reg_txt:7}  {pg}"
                )
        else:
            lines.append("    not run yet")

    # V61 Generalization Ranking
    rank_path = release / "catchup" / "v61-ranking.json"
    if rank_path.is_file():
        ranking = json.loads(rank_path.read_text())
        lines += ["", "## V61 Generalization Ranking (Certified Required to Win)", ""]
        lines.append("    rank  team             family                      score  worst_regime  decay  certified  verdict")
        for idx, row in enumerate(ranking.get("ranked") or [], 1):
            fam = families.get(row["team"], row.get("family", "stage2_ensemble" if row["team"].startswith("ensemble") else "?"))
            lines.append(
                f"    {idx:>4}  {row['team']:16} {fam:27} {row['score']:+6.2f}  "
                f"{str(row['worst_regime']):12}  {row['forward_decay']:5.2f}  "
                f"{str(row['certified']):9}  {row['verdict']}"
            )

    passing = sorted({r["team"] for r in rounds if not r.get("error") and r.get("numerical_status") == "passed"})
    ablation_cert = [r["team"] for r in deep if r.get("verdict") == "certified" and r.get("book_gates_passed")]
    lines += [
        "",
        "## Summary",
        "",
        f"    teams in field             {len(teams)}",
        f"    rounds measured            {len([r for r in rounds if not r.get('error')])} of {len(teams) * design['research_budget']['rounds']}",
        f"    teams passing book gates   {len(passing)} of {len(teams)} ({', '.join(passing) or 'none'})",
        f"    ablation-certified books   {len(ablation_cert)} ({', '.join(ablation_cert) or 'none'})",
        "",
    ]
    return "\n".join(lines) + "\n"


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--is-release", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv[1:])
    text = render(args.release, is_release_path=args.is_release)
    destination = Path(args.out) if args.out else Path(args.release).resolve() / "FINAL-REVIEW.md"
    destination.write_text(text)
    print(text)
    print(f"written to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
