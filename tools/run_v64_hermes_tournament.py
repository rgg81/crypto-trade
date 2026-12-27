#!/usr/bin/env python3
"""V64 Blind All-Auto Tournament Coordinator (12 Alibaba token-plan `auto` teams, per organizer token-economy directive, + Market-Condition Stress Lab v2) via OS-jailed Hermes CLI.

Runs all 12 teams through 3 sequential IS research rounds each:
- Every team runs inside a kernel-isolated `bwrap` jail with ONLY:
  - /work/lane (writable team workspace),
  - /work/kit (read-only audited participant kit),
  - /work/data/training (read-only training mount strictly clipped at the published wall 2026-12-21T00:00:00Z),
  - locked Python 3.13 venv (read-only),
  - the pinned Hermes agent runtime (read-only install + per-team isolated HERMES home carrying
    ONLY the alibaba-token-plan provider config and key; the organizer's own ~/.hermes config,
    credentials vault, sessions, memories and skills are absent from the jail's mount namespace).
- The organizer checkout, full 2021-2026 market store, and all other teams' stages are completely
  absent from the jail's mount namespace.
- Every round's submitted strategy is measured strictly sequentially on CPU 18 with
  OMP_NUM_THREADS=1 via `tools/simple/after_round_v64.py` (serialized by an exclusive file lock)
  and rich leak-free walk-forward regime + 10-crisis feedback is written into the lane for the
  next round.

Usage:
    .venv/bin/python tools/run_v64_hermes_tournament.py --release <release-path> [--concurrency 4] [--teams team-01,team-02]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from crypto_trade.tournament.v64 import native, regimes, templates  # noqa: E402
from crypto_trade.tournament.v64.export import verify_kit  # noqa: E402
from crypto_trade.tournament.v64.release import load_release  # noqa: E402
from crypto_trade.tournament.v64.workspace import training_view  # noqa: E402

STAGE_ROOT = Path.home() / ".top40v64-stage"
HERMES_DIR = Path.home() / ".hermes"
HERMES_AGENT = HERMES_DIR / "hermes-agent"
HERMES_LAUNCHER = HERMES_AGENT / ".hermes" / "bin" / "hermes"
HERMES_TOOLS = HERMES_DIR / "tools"
ALIBABA_PLUGIN_SRC = HERMES_DIR / "plugins" / "model-providers" / "alibaba-token-plan"
MEASURE_LOCK = Path("/tmp/top40v64-measure-cpu18.lock")

# Research CPUs (deliberately disjoint from CPU 18, which is reserved exclusively for official measurement).
RESEARCH_CPUS = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]

# Fast-close breaker: if several teams fail within minutes with nothing committed, the gateway edge
# (not the team) is down; stop the whole field for diagnosis instead of sweeping retries.
FIELD_STOP = threading.Event()
_FASTFAIL_LOCK = threading.Lock()
_FASTFAIL_COUNT = {"n": 0}
_FASTFAIL_TIMES = __import__("collections").deque(maxlen=32)
FASTFAIL_WINDOW_SECONDS = 300
FASTFAIL_BREAKER_THRESHOLD = 2


def _note_fastfail(team: str, number: int, dt: float, rc: int) -> None:
    # Sliding-window breaker: only repeated harness deaths WITHIN the window mean the gateway
    # edge is down. A lone transient blip is retried in-round by the worker loop, not paid for
    # in field-wide stops or lost rounds (V64 field 2026-12-21: one 'Gateway starting: deadline'
    # with a lifetime counter would have stopped the whole field on the next hiccup).
    with _FASTFAIL_LOCK:
        now = time.time()
        _FASTFAIL_TIMES.append(now)
        while _FASTFAIL_TIMES and now - _FASTFAIL_TIMES[0] > FASTFAIL_WINDOW_SECONDS:
            _FASTFAIL_TIMES.popleft()
        count = len(_FASTFAIL_TIMES)
        _FASTFAIL_COUNT["n"] = count
    print(
        f"[{utc_now()}] FAST-FAIL {team} r{number}: hermes exited rc={rc} after {dt:.0f}s "
        f"with no submission (fast-fails in window: {count})",
        flush=True,
    )
    if count >= FASTFAIL_BREAKER_THRESHOLD and not FIELD_STOP.is_set():
        FIELD_STOP.set()
        print(
            f"[{utc_now()}] *** GATEWAY BREAKER OPEN: {count} fast-fails — the field is stopped "
            "for diagnosis (measured rounds are intact; resume with a re-run after fixing) ***",
            flush=True,
        )

SYSTEM_RO_BINDS = (
    "/usr",
    "/lib",
    "/lib64",
    "/bin",
    "/etc/ssl",
    "/etc/resolv.conf",
    "/etc/hosts",
)
OPTIONAL_RO_BINDS = (
    "/etc/alternatives",
    "/etc/fonts",
    "/etc/nsswitch.conf",
    "/etc/ld.so.cache",
    "/etc/ca-certificates",
    "/etc/passwd",
    "/etc/group",
)

TEAM_CONFIG_YAML = """\
# Frozen V64 team harness configuration (organizer-built; single inference route).
model:
  # Pass-2: no silent `auto` routing. Overwritten per launch with the team's
  # frozen roster model; the provisioning placeholder fails tight if never replaced.
  default: "{model}"
  provider: "alibaba-token-plan"

agent:
  reasoning_effort: max
  run_budget_seconds: {budget}

terminal:
  backend: "local"

updates:
  check: false
"""


def team_config_text(budget_seconds: int, model: str = "UNSET-FROZEN-ROSTER-MODEL") -> str:
    return TEAM_CONFIG_YAML.format(budget=int(budget_seconds), model=model)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


QUOTA_WAIT_BUFFER_SECONDS = 120
DEFAULT_QUOTA_WAIT_SECONDS = 900
MAX_ROLLING_QUOTA_WAIT_SECONDS = 7200  # 2 hours; anything longer is a multi-day plan limit

_RESET_DURATION_RE = re.compile(
    r"Resets in\s+(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?",
    re.IGNORECASE,
)

_QUOTA_MARKERS = (
    "resource_exhausted",
    '"error_code":429',
    "code 429",
    "status code: 429",
    "http 429",
    ": 429",
    "\"code\":\"429\"",
    "usage limit reached",
    "rate limit exceeded",
    "ratequota",
    "too many requests",
    "insufficient_quota",
    "quota exceeded",
    "allocated quota",
)


def _detect_quota_reset_seconds(
    log_path: Path,
    offset: int,
    *,
    max_rolling_wait: int = MAX_ROLLING_QUOTA_WAIT_SECONDS,
) -> tuple[bool, int | None, bool, str | None]:
    """Inspect log bytes written since `offset` for 429 / throttle / quota errors on the wire.

    Returns `(is_quota, wait_seconds, is_weekly, reason)`.
    """
    if not log_path.is_file():
        return False, None, False, None
    with log_path.open("rb") as fh:
        fh.seek(max(0, offset))
        raw = fh.read()
    chunk = raw[-32768:].decode("utf-8", errors="replace")
    lowered = chunk.lower()
    is_quota = any(marker in lowered for marker in _QUOTA_MARKERS)
    if not is_quota:
        return False, None, False, None

    reason = None
    for line in chunk.splitlines():
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if any(marker in low for marker in _QUOTA_MARKERS):
            reason = s[:400]
            break
    reason = reason or "429/quota throttle"

    wait_seconds: int | None = None
    m = _RESET_DURATION_RE.search(chunk)
    if m and any(m.groups()):
        days = int(m.group(1) or 0)
        hours = int(m.group(2) or 0)
        minutes = int(m.group(3) or 0)
        seconds = int(m.group(4) or 0)
        wait_seconds = days * 86400 + hours * 3600 + minutes * 60 + seconds

    is_weekly = (
        "weekly" in lowered
        or "month" in lowered
        or (wait_seconds is not None and wait_seconds > max_rolling_wait)
    )
    if wait_seconds is None:
        wait_seconds = DEFAULT_QUOTA_WAIT_SECONDS
    return True, wait_seconds, is_weekly, reason


def host_alibaba_key() -> str:
    """Resolve the organizer's ALIBABA_TOKEN_PLAN_API_KEY from env or ~/.hermes/.env."""
    key = os.environ.get("ALIBABA_TOKEN_PLAN_API_KEY", "").strip()
    if key:
        return key
    env_path = HERMES_DIR / ".env"
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("ALIBABA_TOKEN_PLAN_API_KEY=") and not line.startswith("#"):
                key = line.split("=", 1)[1].strip().strip('"').strip("'")
                if key:
                    return key
    raise SystemExit(
        "ALIBABA_TOKEN_PLAN_API_KEY is not in the environment nor ~/.hermes/.env; "
        "the field needs the organizer token-plan key to launch teams"
    )


def ensure_team_hermes_home(team: str, api_key: str) -> Path:
    """Build the per-team isolated HERMES home (config + plugin + key only; no organizer state)."""
    home = STAGE_ROOT / "hermes-homes" / team
    hd = home / ".hermes"
    (hd / "plugins" / "model-providers").mkdir(parents=True, exist_ok=True, mode=0o700)
    (hd / "skills").mkdir(exist_ok=True)
    # PM resolves the install's committed dependency environment through HERMES_HOME/installs;
    # each team gets its own writable copy (locks are per-launch, never shared across teams).
    installs = hd / "installs"
    if not installs.exists():
        src = Path.home() / ".hermes" / "installs"
        if not src.is_dir():
            raise SystemExit(f"missing PM installs store for the Hermes runtime: {src}")
        shutil.copytree(src, installs, symlinks=True)
    plugin_dest = hd / "plugins" / "model-providers" / "alibaba-token-plan"
    if not plugin_dest.is_dir():
        plugin_dest.mkdir(parents=True, exist_ok=True)
        for name in ("__init__.py", "plugin.yaml"):
            src = ALIBABA_PLUGIN_SRC / name
            if not src.is_file():
                raise SystemExit(f"missing alibaba-token-plan plugin file: {src}")
            shutil.copyfile(src, plugin_dest / name)
    (hd / "config.yaml").write_text(team_config_text(5400), encoding="utf-8")
    env_text = f"ALIBABA_TOKEN_PLAN_API_KEY={api_key}\n"
    env_file = hd / ".env"
    if not env_file.is_file() or env_file.read_text(encoding="utf-8") != env_text:
        env_file.write_text(env_text, encoding="utf-8")
        env_file.chmod(0o600)
    return home


_PROMPT_LEAK = __import__("re").compile(
    r"\bV(?!64\b)\d{2}\b|\bv(?!64\b)\d{2}\b|bur" + "ned"
    r"|\b\d+\s*/\s*\d+\s+(?:books|teams|pass)"
    r"|(?:holdout|catchup)[^\n]{0,40}[-+]?\d+\.?\d*\s*(?:%|Sharpe)"
)
_PROMPT_TEAM = __import__("re").compile(r"\b[Tt]eam[- _]?\d{1,3}\b|\bTEAM[- _]\d{1,3}\b")


def _guard_prompt(text, where="round prompt", own=None):
    """Pass-2 HIGH-3c (pass-3 corrected): block other editions' outcomes, organizer window
    knowledge and FOREIGN lane ids. The team's own id appears legitimately in structural repair
    failures generated about its own lane; scope values never carry ids."""
    hit = _PROMPT_LEAK.search(text)
    if hit:
        raise AssertionError(f"{where} would leak {hit.group(0)!r}; organizer bug")
    own_str = str(own) if own else None
    for m in _PROMPT_TEAM.finditer(text):
        if own_str is None or m.group(0) != own_str:
            raise AssertionError(f"{where} would leak cross-lane id {m.group(0)!r}; organizer bug")


def _live_budget() -> regimes.RiskBudget:
    """The RiskBudget EXACTLY as the frozen design declares it (B5: prompt law == grader law).
    Falls back to code defaults only if the design is absent (synthetic smoke)."""
    design_path = ROOT / "tournament" / "top40-v64" / "design.json"
    try:
        raw = json.loads(design_path.read_text())["regimes"]["risk_budget"]
    except (OSError, ValueError, KeyError):
        return regimes.RiskBudget()
    import dataclasses

    allowed = {f.name for f in dataclasses.fields(regimes.RiskBudget)}
    return regimes.RiskBudget(**{k: v for k, v in raw.items() if k in allowed})


def _envelope_block() -> str:
    """I5: achievable envelope rendered from the SAME RiskBudget the grader instantiates from the
    FROZEN DESIGN (B5) — the prompt can never drift from the law. States only the law itself: no
    feasibility verdicts, no reference books, no tape numbers (adversarial review: even a
    qualitative 'proven satisfiable + which layers suffice' line discloses organizer-only state)."""
    b = _live_budget()
    pct = lambda x: f"{x * 100:g}"  # noqa: E731
    return (
        "ACHIEVABLE ENVELOPE (V64 — every figure below is the frozen law the grader runs, from the "
        "same code path that grades you):\n"
        f"- Caps: |net exposure| <= {pct(b.net_ceiling)}%, |market beta| <= {pct(b.beta_ceiling)}%, "
        f"|net|/gross <= {pct(b.net_ratio_ceiling)}%, and your realized daily volatility must be >= "
        f"{pct(b.min_vol_footprint)}% of the basket's over each phase (a book that barely moves is "
        "illegal — participation is an obligation, not an option).\n"
        f"- RALLY obligation is AGGREGATED and PATH-based (R4): in each rally window the grader "
        f"takes the basket's maximum intra-window run-up and your best intra-window mark. "
        f"Participation means best-mark / run-up >= {pct(b.rally_vol_capture_fraction)}% x "
        f"(your window vol / basket window vol) AND >= {pct(b.rally_min_raw_capture)}% of the run-up "
        "outright — together in at least round("
        f"{b.rally_min_window_fraction:.3f} x n) of the n rally windows (e.g. 2 of 3 — a single soft "
        f"miss does not fail the scorecard); the only hard per-window rally ban remains ending more "
        f"than {pct(b.rally_max_loss)}% below where the window started. Riding the up-leg and "
        "de-risking into the break is credited; shrinking exposure fails the outright floor, and "
        "the volatility-footprint floor above forbids ghost participation.\n"
        f"- CHOP obligation is beta-matched ALPHA: in each chop window your return must beat "
        f"(window_beta clamped to |.|<={pct(b.beta_ceiling)}%) x basket_return by >= "
        f"-{pct(b.chop_alpha_tolerance)}pp, and never lose more than {pct(b.chop_max_loss)}% outright. "
        "Riding your own market sleeve passes; only decay against your own exposure fails. If the "
        f"basket itself fell >= {pct(b.chop_crash_like_drawdown)}% peak-to-trough inside a chop "
        "window, the alpha obligation is WAIVED there and only the large-loss floor binds; every "
        "waiver is shown in your feedback.\n"
        f"- CRASH obligation is preservation: per crash window drawdown <= {pct(b.crash_max_drawdown)}%, "
        f"worst day >= -{pct(b.crash_worst_day)}%, and no worse than the basket when the block net "
        "actually fell (V-shaped blocks never demand participation).\n"
        "- DATA LAW: report returns for every trading day of every phase — a scorecard that cannot "
        "run (coverage < 60% of phase days, gaps, or not_run) FAILS the phase gate outright.\n"
        "- The regime law is structural and basket-relative: no absolute Sharpe bar exists anywhere "
        "in it. Books fail by being flat in rallies, carrying unmanaged beta through crashes, decaying "
        "vs their own sleeve, or not participating — never because the market 'the tape' decided.\n\n"
    )


def build_prompt(
    team: str, family: str, scope: str, number: int, total_rounds: int, minutes: int,
    *, fix_errors: list[str] | None = None,
) -> str:
    commit_minute = max(5, int(minutes * 0.45))
    stop_minute = max(commit_minute + 5, int(minutes * 0.8))
    if fix_errors:
        joined = "\n".join(f"  - {e}" for e in fix_errors)
        repeat_rule = (
            "CRITICAL: This is Round " + str(number) + ". NEVER copy `/work/lane/previous-round/strategy.py` "
            "or `configuration.json` unchanged — unchanged repeats are strictly REJECTED! "
            "Inspect `/work/lane/previous-round/feedback.md` AND every experiment script/output already in `/work/lane/`. "
            "Synthesize your BEST NEW Round " + str(number) + " improvement into `/work/lane/strategy.py` and `/work/lane/configuration.json` "
            "(if your experiment scripts were ephemeral, run ONE fast <45s vectorized test script first to verify your targeted fix "
            "for the issues named in `previous-round/feedback.md`, then immediately write the new strategy). "
            if number > 1
            else "Inspect all experiment scripts/outputs already in `/work/lane/` and immediately synthesize your best candidate "
            "into `/work/lane/strategy.py`, `/work/lane/configuration.json`, and `/work/lane/NOTES.md`. "
        )
        _body = (
            f"ROUND WRAP-UP / STRUCTURAL REPAIR (Round {number} of {total_rounds}).\n\n"
            f"Your lane requires repair before host measurement:\n{joined}\n\n"
            f"{repeat_rule}\n"
            f"Requirements: assigned family is '{family}', max 5 tunable numeric/bool parameters in configuration.json, "
            f"allowlisted imports only, no ticker/date/epoch literals, no `.open` attribute access, use `ctx.limits`.\n"
            f"Run `python /work/kit/check_lane.py /work/lane --family {family}` and confirm it prints PREFLIGHT PASSED.\n"
            f"Commit your files cleanly and finish promptly."
        )
        _guard_prompt(_body, own=team)
        return _body

    family_obj = next(f for f in templates.STRATEGY_FAMILIES if f.name == family)
    if number == 1:
        continuation = (
            "ROUND 1 (FRESH START): /work/lane is empty. Read /work/kit/docs/WORKFLOW.md, /work/kit/docs/API.md, "
            "/work/kit/docs/GENERALIZATION.md, /work/kit/docs/RULES.json, and /work/kit/templates/strategy.py first.\n"
        )
    else:
        continuation = (
            f"ROUND {number} OF {total_rounds} (CONTINUATION): /work/lane/previous-round/ holds your files from Round {number - 1} "
            f"AND the host's authoritative measurement in /work/lane/previous-round/feedback.md and feedback.json.\n"
            f"1. Read /work/lane/previous-round/feedback.md FIRST — every number there is from the real engine (both 1x and 2x costs, "
            f"all 5 folds, historical regime blocks, walk-forward crash/rally/chop verdicts, and all 10 synthetic crisis results).\n"
            f"2. Do NOT copy `/work/lane/previous-round/strategy.py` unchanged into `/work/lane/`! Only write `/work/lane/strategy.py` "
            f"and `/work/lane/configuration.json` once you have implemented a GENUINE MATERIAL IMPROVEMENT (unchanged repeats are rejected).\n"
            f"   - If Round {number - 1} failed any gate (at 1x or 2x cost, or any crisis), diagnose the exact failure and fix the underlying mechanism or risk control.\n"
            f"   - If Round {number - 1} passed the book gates, push for real out-of-sample generalization: repair your weakest regime in the "
            f"walk-forward feedback (crash / rally / chop), increase net excess return over the risk-matched equal-weight hold control "
            f"(certification requires >= 2%/yr material excess and >= 4/5 folds won versus your beta sleeve), reduce 2x-cost drag, and verify robustness across parameter neighbors.\n"
        )

    _body2 = (
        f"You are an isolated quantitative research team in a blind crypto perpetuals portfolio tournament (Round {number} of {total_rounds}).\n"
        f"You are operating inside the Hermes agent harness with terminal, file and code-execution tools. This conversation is your ONLY "
        f"round session and it will be discarded: everything you want to keep MUST be written to /work/lane before you finish.\n"
        f"Your ONLY workspace is /work/lane. The read-only kit is /work/kit and the clipped training mount is /work/data/training "
        f"(2021-10-04 up to the PUBLISHED WALL at 2026-12-21 UTC exclusive; no bar beyond the wall exists in your mount).\n\n"
        f"ASSIGNED STRATEGY FAMILY: {family}\n"
        f"  Mechanism: {family_obj.mechanism}\n"
        f"  Typical regime profile: {family_obj.expected_regime_strength}\n"
        f"ASSIGNED ECONOMIC SCOPE:\n"
        f"  {scope}\n\n"
        f"{continuation}\n"
        f"HOW YOUR ENTRY IS JUDGED (REAL ENGINE AT ROUND END):\n"
        f"When you finish, the host automatically evaluates /work/lane/strategy.py and /work/lane/configuration.json "
        f"through the coupled weekly-rebalancing engine (Monday 00:00 UTC decisions, 3h execution delay, stops, funding, "
        f"participation limits, 15% drawdown governor) at BOTH 1x costs (5 bps fee + 2.5 bps slip) AND 2x costs (10 bps + 5 bps).\n"
        f"NOTE: Do NOT call `t14` mailbox commands — there is no live mailbox in this mode; do ALL backtesting locally in Python "
        f"against /work/data/training using t14data.TrainingData and t62sdk, then leave your best files in /work/lane.\n\n"
        f"HARD REQUIREMENTS & GATES (BOTH 1x AND 2x COSTS MUST PASS):\n"
        f"- configuration.json MUST include `\"family\": \"{family}\"` and at most 5 numeric/boolean tunable parameters (counted recursively).\n"
        f"- V64 WALL LAW: organizer feedback exists ONLY strictly before the published wall; the sealed primary gate runs 104 weeks beyond it and NOTHING about it is disclosed before the reveal — there is no development ladder to chase. Your lane MUST ship SPLIT.json + SELF_TEST.json (a pre-registered validation split inside the visible slice; copy /work/kit/templates/split.json and self_test.json): the host replays your declared windows with its own engine (stress_lab.py --selftest) and grades the claim-vs-replay INTEGRITY DELTA every round, and the +-20% plateau test is BINDING.\n"
        f"- strategy.py MUST define `build_strategy(configuration)` returning an object with `decide(ctx) -> Book` (optional `fit(training)`).\n"
        f"- Always use `ctx.limits` (max_positions=40, max_abs_weight=0.15, gross<=1.0, stop in [0.03, 0.18]) — NEVER bare `BookLimits()`.\n"
        f"- Two-layer 'no-surprise' risk control (shipped in `t62sdk`): combine volatility-adaptive position stops (`stop_from_vol(..., limits=ctx.limits)`) "
        f"with causal portfolio drawdown throttling (`drawdown_risk_scale(ctx.account)`), dual-window vol targeting (`dual_window_vol`), "
        f"`enforce_exposure_limits`, and optional causal regime/crash guards (`factor_health_scale`, `crash_de_risk_scale`).\n"
        f"- MANDATORY UNSEEN-CONDITION STRESS TESTING (`/work/kit/stress_lab.py`): The visible tape (2021-Q4 top + the 2022 bear/collapse year) is NOT the regime mix beyond the wall; "
        f"real unseen market conditions contain prolonged multi-quarter bears, grinding altcoin winters with hostile funding and a terminal V-recovery, "
        f"carry-unwind stagflation (funding flips against crowded shorts on a flat tape), dominance rotations, flash-crash cascades, V-bottom whipsaws, "
        f"extended chop, adverse funding squeezes, 3x-cost liquidity droughts, bear-mirrored regimes, sudden delistings, spliced real depeg-episode histories, "
        f"single-name governance implosions (FTT-style), multi-name collapse cascades (LUNA/USTC-style) and a dead-cat-bounce grinding bear (V64 P3). "
            f"V64 ALSO ships a 4-tape SYNTHETIC RALLY suite judged on PARTICIPATION: rungs with basket upside >= +30% must be captured >= 15% NET of 2x costs "
            f"at the final gate (or you may declare capital_preservation_sleeve in configuration.json and forfeit all-weather certification). Run `python /work/kit/stress_lab.py /work/lane --fast` and the --rally-curve mode during iteration "
        f"and `python /work/kit/stress_lab.py /work/lane --full --plateau --capacity` before submission so your book survives ALL 19 stress conditions in the five classes, ADDS CAPACITY at thin depth (P4) AND passes +-20% parameter perturbations! "
        f"Host feedback scores each round on a cross-class crisis set whose victims/anchors are RE-DRAWN per measurement (you cannot memorize one fixed tape) and grades the "
        f"severity ladder: how FAST your economics degrade matters, not just passing rung 1. A book that only survives by going fully flat still fails the participation "
        f"obligations of rally/recovery blocks." + "\n"
        f"- Static AST review: ONLY allowlisted imports (t62sdk, numpy, pandas, scipy, sklearn, statsmodels, lightgbm, math, statistics, "
        f"collections, itertools, functools, dataclasses, typing, enum, heapq, bisect, operator, random). NO os/sys/pathlib/json/datetime/time; "
        f"NO ticker literals (except 'BTC'/'ETH' as first positional arg to ctx.benchmark); NO ISO dates; NO epoch integers; NO `.open` attribute (use df['open']).\n"
        f"- Book gates (1x AND 2x; process discipline, NOT a dev-Sharpe race): max hourly drawdown <= 12%, crash drawdown <= 10%, worst day >= -4%, underwater EXCESS over the equal-weight basket's own longest in-window burial <= 13,140 h, "
        f"annual 1-way turnover <= 104, annual fill cost <= 5%, max single-symbol gross share <= 25%, effective breadth 1/sum(w_share^2) >= 12, "
        f"|net exposure| <= 0.45 AND |net|/gross <= 0.50, |market beta| <= 0.50, active hours >= 10%, every fold clearing ALL risk gates at 1x AND 2x, "
        f"AND crisis-fold resilience on every fold whose basket outcome meets the frozen crash rule (return <= -15% OR DD >= 35% net-down: max DD <= 10% each, fold net >= -2.25% each, compounded set-loss cap -9%). Fold WINS are sleeve-relative: a fold counts when your fold return beats your own beta-clamped basket exposure; needing >= 4/5 won at 1x, >= 3/5 at 2x, and the bear-block mean-Sharpe wall are RECORDED as advisory on the visible slice under the wall law — they bind your SEALED replays, not your IS admission.\n"
        f"- All-weather & certification bar: to WIN, your book must satisfy the V64 regime law (the AGGREGATED, beta-relative "
        f"obligations in ACHIEVABLE ENVELOPE below) across crash / rally / chop windows, "
        f"pass all 19 stress shocks across the five classes (<= 15% DD/loss), AND certify on the 24-block beta-neutralized pooled signal test (>= 2%/yr alpha, positive 5% LB, non-negative down-regime alpha).\n\n"
        + _envelope_block() +
        f"STRICT TIME & FILE DISCIPLINE: You have {minutes} minutes of wall clock for this round, and you MUST save all experiment scripts as `.py` files in `/work/lane/` "
        f"(never ephemeral inline heredocs). Keep backtest scripts fast and vectorized (<30s each), run 2-3 focused experiments, and "
        f"commit your first working NEW `/work/lane/strategy.py`, `/work/lane/configuration.json`, `/work/lane/NOTES.md` and pass "
        f"`check_lane.py` BY MINUTE {commit_minute} — then overwrite them as you validate stronger improvements! Do NOT keep running endless sweeps past minute {stop_minute}; "
        f"between minute {stop_minute} and {minutes} only final validation and clean-up. The clock is enforced: at budget expiry your lane is measured as-is.\n\n"
        f"RESEARCH PROCESS FOR THIS ROUND:\n"
        f"1. Inspect the kit docs and /work/data/training (bars, funding, membership) with Python.\n"
        f"2. Use the shipped engine-aligned simulator & crisis suite `/work/kit/stress_lab.py` (no need to write a buggy custom simulator from scratch — "
        f"you can import or call `stress_lab.py` directly alongside fast vectorized signal research scripts in `/work/lane/`).\n"
        f"3. Form a clear falsifiable economic hypothesis within the '{family}' family designed to survive BOTH historical 8 folds (1x/2x costs) AND "
        f"unseen disasters (prolonged bear, flash crash, V-whipsaw, extended chop, funding squeeze, 3x-cost liquidity crunch, mirrored bear tape, "
        f"delisting/stale bars, single-name implosion, multi-name cascade). "
        f"Verify ablation excess vs risk-matched equal-weight AND check `stress_lab.py --full --plateau` for parameter stability.\n"
        f"4. Write clean, fast, deterministic `/work/lane/strategy.py` and `/work/lane/configuration.json` (each weekly decide() must be fast — well under 1s so a 200-week replay finishes in <1 min!).\n"
        f"5. Write `/work/lane/NOTES.md` with your economic prior, mechanism, ablation result, falsifier, and `stress_lab.py --full --plateau` findings.\n"
        f"6. MANDATORY FINAL CHECK: run `python /work/kit/check_lane.py /work/lane --family {family}` (must print `PREFLIGHT PASSED`) AND "
        f"`python /work/kit/stress_lab.py /work/lane --full --plateau` (repair any crisis FAIL or brittle parameter!).\n"
        f"When both checks pass and your best round-{number} files are saved in /work/lane, summarize your thesis, implementation, and crisis/plateau results concisely and finish."
    )
    _guard_prompt(_body2, own=team)
    return _body2


def ensure_shared_mounts(release_path: Path) -> tuple[Path, Path]:
    """Ensure the reviewed kit and clipped training mount exist under STAGE_ROOT."""
    import pandas as pd
    from crypto_trade.tournament.v9.snapshot import build_is_mount

    release = load_release(release_path)
    kit_source = Path(release.artifacts["kit"]["path"]).parent
    kit_id = verify_kit(kit_source, design=release.design)
    kit_dest = STAGE_ROOT / "kits" / kit_id
    if not kit_dest.exists():
        shutil.copytree(kit_source, kit_dest, copy_function=shutil.copyfile)
    if verify_kit(kit_dest, design=release.design) != kit_id:
        raise RuntimeError("staged kit verification failed")

    training_root = STAGE_ROOT / "training"
    training_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    cut = pd.Timestamp(release.design["calendar"]["training"]["end"])
    existing = sorted(training_root.glob("is-*"))
    training_mount = None
    for cand in existing:
        try:
            training_view(cand, design=release.design)
            training_mount = cand
            break
        except Exception:
            continue
    if training_mount is None:
        identity = build_is_mount(release.store.root, training_root, cut=cut)
        training_mount = training_root / ("is-" + identity)
        training_view(training_mount, design=release.design)
    return kit_dest, training_mount


def gateway_probe(api_key: str, models, *, attempts: int = 3, retry_seconds: int = 60) -> None:
    """Pre-flight every distinct roster model (organizer law: the field runs the uniform `auto` route)."""
    if not models:
        raise SystemExit("gateway_probe: empty model roster — the frozen assignments must be explicit")
    for m in sorted(set(models)):
        _probe_one_model(api_key, m, attempts=attempts, retry_seconds=retry_seconds)


def _probe_one_model(api_key: str, model: str, *, attempts: int = 3, retry_seconds: int = 60) -> None:
    """Pre-flight: live token-plan streaming request asserting the model is served and its id echoes."""
    base_url = os.environ.get(
        "ALIBABA_TOKEN_PLAN_BASE_URL",
        "https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
    )
    payload = json.dumps(
        {
            "model": model,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": 48,
            "messages": [{"role": "user", "content": "Reply with exactly: PROBE-OK 2+2=4"}],
        }
    ).encode()
    last = ""
    for attempt in range(1, attempts + 1):
        req = subprocess.run(
            [
                "curl", "-sS", "--max-time", "120", "-N",
                f"{base_url.rstrip('/')}/chat/completions",
                "-H", f"Authorization: Bearer {api_key}",
                "-H", "Content-Type: application/json",
                "--data-binary", "@-",
            ],
            input=payload.decode(),
            capture_output=True,
            text=True,
            check=False,
        )
        out = req.stdout or ""
        last = (out or req.stderr)[-400:]

        def _chunks():
            for line in out.splitlines():
                if line.startswith("data: ") and line != "data: [DONE]":
                    try:
                        yield json.loads(line[len("data: "):])
                    except json.JSONDecodeError:
                        continue

        # The gateway must stream a visible content delta and echo the requested model id for every
        # roster model. (V53 probed for a literal reply string; models that phrase the answer
        # differently failed a check that was about reachability, not compliance.)
        chunks = list(_chunks())
        delta_text = "".join(
            (c.get("choices") or [{}])[0].get("delta", {}).get("content")
            or (c.get("choices") or [{}])[0].get("delta", {}).get("reasoning_content")
            or ""
            for c in chunks
        )
        echoed = any(c.get("model") == model for c in chunks)
        if echoed and delta_text.strip():
            print(
                f"[{utc_now()}] PREFLIGHT PASS (attempt {attempt}): token-plan `{model}` streamed a "
                "live content delta with model-id echo",
                flush=True,
            )
            return
        print(
            f"[{utc_now()}] preflight attempt {attempt}/{attempts} failed: {last[:200]}",
            flush=True,
        )
        if attempt < attempts:
            time.sleep(retry_seconds)
    raise SystemExit(f"PREFLIGHT FAIL after {attempts} attempts: {last}")


def run_jailed_hermes(
    *,
    stage: Path,
    kit: Path,
    training_mount: Path,
    team_home: Path,
    prompt: str,
    model: str,
    cpu: int,
    timeout_seconds: int,
    log_path: Path,
) -> tuple[int, float]:
    """Launch the pinned Hermes CLI (`hermes chat` oneshot) inside a strict blind bwrap jail."""
    venv = STAGE_ROOT / "venv"
    py_dir = STAGE_ROOT / "python"
    lane = stage / "lane"
    lane.mkdir(parents=True, exist_ok=True, mode=0o700)
    prompt_file = stage / "round-prompt.md"
    prompt_file.write_text(prompt, encoding="utf-8")

    budget = max(120, timeout_seconds - 120)
    # Hermes 0.23.0 rejects --run-budget/--no-restore-cwd on the CLI; the budget is a config value
    # and --in already freezes the session cwd. Rewrite this team's config per launch (rounds of one
    # team are sequential; each team owns its home).
    (team_home / ".hermes" / "config.yaml").write_text(
        team_config_text(budget, model), encoding="utf-8")
    argv = [
        "taskset", "-c", str(cpu),
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
    ]
    for p in SYSTEM_RO_BINDS:
        argv += ["--ro-bind", p, p]
    for p in OPTIONAL_RO_BINDS:
        argv += ["--ro-bind-try", p, p]
    argv += [
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--tmpfs", str(Path.home()),
        # Per-team isolated HERMES home; only the pinned runtime trees are re-mounted read-only.
        "--bind", str(team_home), str(Path.home()),
        "--ro-bind", str(HERMES_AGENT), str(HERMES_AGENT),
        "--ro-bind", str(HERMES_TOOLS), str(HERMES_TOOLS),
        "--ro-bind", str(venv), str(venv),
        "--ro-bind", str(py_dir), str(py_dir),
        "--dir", "/work",
        "--bind", str(lane), "/work/lane",
        "--ro-bind", str(kit), "/work/kit",
        "--ro-bind", str(training_mount), "/work/data/training",
        "--ro-bind", str(prompt_file), "/work/prompt.md",
        "--setenv", "HOME", str(Path.home()),
        "--setenv", "HERMES_HOME", str(Path.home() / ".hermes"),
        "--setenv", "PATH", f"{venv / 'bin'}:/usr/bin:/bin",
        "--setenv", "PYTHONPATH", "/work/kit",
        "--setenv", "T14_TRAINING_DATA", "/work/data/training",
        "--setenv", "OMP_NUM_THREADS", "1",
        "--setenv", "OPENBLAS_NUM_THREADS", "1",
        "--setenv", "MKL_NUM_THREADS", "1",
        "--setenv", "NUMEXPR_NUM_THREADS", "1",
        "--setenv", "VECLIB_MAXIMUM_THREADS", "1",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--chdir", "/work/lane",
        str(HERMES_LAUNCHER),
        "chat",
        "--oneshot",
        "--query-file", "/work/prompt.md",
        "--model", model,
        "--provider", "alibaba-token-plan",
        "--reasoning", "max",
        "--format", "stream-json",
        "--toolsets", "terminal,file,code_execution,todo",
        "--max-turns", "600",
        "--in", "/work/lane",
        "--ignore-rules",
        "--yolo",
    ]
    started = time.monotonic()
    with log_path.open("a", encoding="utf-8") as logf:
        logf.write(f"\n=== HERMES LAUNCH {utc_now()} model={model} provider=alibaba-token-plan cpu={cpu} timeout={timeout_seconds}s ===\n")
        logf.flush()
        try:
            proc = subprocess.run(
                argv,
                stdout=logf,
                stderr=subprocess.STDOUT,
                timeout=timeout_seconds + 180,
                check=False,
            )
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            logf.write(f"\n=== HERMES TIMEOUT after {timeout_seconds + 180}s ===\n")
            rc = 124
    return rc, time.monotonic() - started


def copy_previous_round(prev_stage: Path, next_stage: Path) -> None:
    """Populate next_stage/lane/previous-round/ with the team's own prior work + host feedback."""
    prev_lane = prev_stage / "lane"
    dest = next_stage / "lane" / "previous-round"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    keep_names = (
        "strategy.py",
        "configuration.json",
        "registration.json",
        "comparators.json",
        "robustness.json",
        "NOTES.md",
        "research_backtest.py",
        "feedback.md",
        "feedback.json",
    )
    for name in keep_names:
        src = prev_lane / name
        if src.is_file():
            shutil.copy2(src, dest / name)


def measure_serialized(
    release_path: Path, stage: Path, team: str, number: int, log_path: Path, *, training_mount: Path | None = None
) -> dict:
    """Run tools/simple/after_round_v64.py strictly sequentially on CPU 18 with OMP_NUM_THREADS=1."""
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
        "VECLIB_MAXIMUM_THREADS": "1",
    }
    from crypto_trade.tournament.v64.release import load_release
    _cpus = ",".join(str(c) for c in load_release(release_path).design["runtime"]["cpu_ids"])
    cmd = [
        "taskset", "-c", _cpus,
        str(ROOT / ".venv/bin/python"),
        str(ROOT / "tools/simple/after_round_v64.py"),
        "--release", str(release_path),
        "--stage", str(stage),
        "--team", team,
        "--round", str(number),
    ]
    if training_mount is not None:
        cmd += ["--training", str(training_mount)]
    # V64: organizer-side cross-class fast set + deterministic per-(release,team,round) stress draw;
    # the final round additionally runs the 1.0/1.5 severity ladder for the degradation curve.
    cmd += [x for s in FAST_STRESS_SCENARIOS for x in ("--stress-scenario", s)]
    cmd += ["--stress-draw", str(stress_draw(release_path, team, number))]
    if number >= 3:
        cmd += ["--stress-severity", "1.0", "--stress-severity", "1.5"]
    MEASURE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with MEASURE_LOCK.open("a+") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        try:
            started = time.monotonic()
            proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, check=False)
            elapsed = time.monotonic() - started
        finally:
            fcntl.flock(lockf, fcntl.LOCK_UN)

    with log_path.open("a", encoding="utf-8") as logf:
        logf.write(f"\n=== HOST MEASURE {utc_now()} rc={proc.returncode} elapsed={elapsed:.1f}s ===\n")
        logf.write(proc.stdout)
        if proc.stderr:
            logf.write("\n[stderr]\n" + proc.stderr)

    parsed = {}
    for line in reversed(proc.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                break
            except Exception:
                pass
    parsed["measure_returncode"] = proc.returncode
    parsed["measure_seconds"] = round(elapsed, 1)
    return parsed


def check_structural_host(release_path: Path, stage: Path, team: str, *, number: int = 1) -> tuple[bool, list[str]]:
    sys.path.insert(0, str(ROOT / "tools/simple"))
    from after_round_v64 import structural_admission

    lane = stage / "lane"
    strat, cfg = lane / "strategy.py", lane / "configuration.json"
    if not strat.is_file():
        return False, ["missing /work/lane/strategy.py"]
    if not cfg.is_file():
        return False, ["missing /work/lane/configuration.json"]
    if number > 1:
        prev = lane / "previous-round"
        p_strat, p_cfg = prev / "strategy.py", prev / "configuration.json"
        if (
            p_strat.is_file()
            and p_cfg.is_file()
            and strat.read_bytes() == p_strat.read_bytes()
            and cfg.read_bytes() == p_cfg.read_bytes()
        ):
            return False, [
                "strategy.py and configuration.json are still byte-identical to previous-round/ "
                "(likely because the research turn timed out before committing your new model); "
                "synthesize your best Round experiment from /work/lane/ into strategy.py and "
                "configuration.json now so this round produces a materially improved submission"
            ]
    res = structural_admission(release_path, team, strat, cfg)
    return bool(res["passed"]), list(res.get("failures") or [])


def run_team_all_rounds(
    *,
    release_path: Path,
    release_short: str,
    team: str,
    family: str,
    model: str,
    effort: str,
    scope: str,
    kit: Path,
    training_mount: Path,
    team_home: Path,
    rounds: int,
    cpu: int,
    round_timeout: int,
    max_retries: int,
    max_quota_wait: int = MAX_ROLLING_QUOTA_WAIT_SECONDS,
    max_quota_waits: int = 6,
) -> dict:
    runs_dir = release_path / "hermes-runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    summary = dict(team=team, family=family, model=model, effort=effort, rounds={})

    for number in range(1, rounds + 1):
        if FIELD_STOP.is_set():
            print(f"[{utc_now()}] {team} r{number} SKIPPED — field stopped by the gateway breaker", flush=True)
            summary["rounds"][str(number)] = dict(team=team, round=number, skipped_field_stop=True)
            break
        stage = STAGE_ROOT / f"hermes-{release_short}-{team}-r{number}"
        record_path = runs_dir / f"{team}-r{number}.json"
        report_path = release_path / "simple" / f"{team}-r{number}" / "report.json"

        if record_path.is_file() and report_path.is_file():
            existing = json.loads(record_path.read_text())
            if existing.get("measured") is True:
                print(
                    f"[{utc_now()}] {team} r{number} [{family} | {model}] ALREADY MEASURED "
                    f"(status={existing.get('status')}, dev={existing.get('development_sharpe')}) — skipping",
                    flush=True,
                )
                summary["rounds"][str(number)] = existing
                continue

        lane_dir = stage / "lane"
        if lane_dir.exists():
            shutil.rmtree(lane_dir)
        stage.mkdir(parents=True, exist_ok=True, mode=0o700)
        lane_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if number > 1:
            prev_stage = STAGE_ROOT / f"hermes-{release_short}-{team}-r{number - 1}"
            copy_previous_round(prev_stage, stage)

        log_path = runs_dir / f"{team}-r{number}.log"
        print(f"[{utc_now()}] START {team} r{number}/{rounds} [{family}] model={model}({effort}) cpu={cpu}", flush=True)

        minutes = max(15, round(round_timeout / 60))
        prompt = build_prompt(team, family, scope, number, rounds, minutes)
        total_research_s = 0.0
        attempts = 0
        quota_waits = 0
        quota_aborted = False
        quota_reason: str | None = None
        struct_ok = False
        struct_failures: list[str] = []

        attempt = 1
        max_attempts = max_retries + 1
        fastfailed = False
        fastfail_events = 0
        while attempt <= max_attempts and not FIELD_STOP.is_set():
            attempts = attempt
            cur_prompt = prompt if attempt == 1 else build_prompt(
                team, family, scope, number, rounds, minutes,
                fix_errors=struct_failures if struct_failures else None,
            )
            cur_timeout = (
                round_timeout if (attempt == 1 or fastfail_events) else min(1200, round_timeout)
            )
            log_offset = log_path.stat().st_size if log_path.is_file() else 0
            rc, dt = run_jailed_hermes(
                stage=stage,
                kit=kit,
                training_mount=training_mount,
                team_home=team_home,
                prompt=cur_prompt,
                model=model,
                cpu=cpu,
                timeout_seconds=cur_timeout,
                log_path=log_path,
            )
            total_research_s += dt
            struct_ok, struct_failures = check_structural_host(release_path, stage, team, number=number)
            if struct_ok:
                break

            is_quota, wait_s, is_weekly, reason = (
                _detect_quota_reset_seconds(log_path, log_offset, max_rolling_wait=max_quota_wait)
                if rc != 0
                else (False, None, False, None)
            )
            if (
                rc != 0
                and dt < FASTFAIL_WINDOW_SECONDS
                and not is_quota
                and not (stage / "lane" / "strategy.py").is_file()
            ):
                # Nothing was even attempted: the harness/gateway died, not the team. Retry the
                # SAME round with the full clock (up to twice); only a windowed burst across the
                # field trips the breaker, and only a persistent per-round failure loses the round.
                _note_fastfail(team, number, dt, rc)
                if fastfail_events < 2 and not FIELD_STOP.is_set():
                    fastfail_events += 1
                    time.sleep(90)
                    continue
                fastfailed = True
                break
            if is_quota:
                if is_weekly or (wait_s is not None and wait_s > max_quota_wait):
                    quota_aborted = True
                    quota_reason = reason
                    print(
                        f"[{utc_now()}] QUOTA STOP {team} r{number} [{model}] "
                        f"(weekly/long wait={wait_s}s > {max_quota_wait}s): {reason}",
                        flush=True,
                    )
                    break
                if quota_waits >= max_quota_waits:
                    quota_aborted = True
                    quota_reason = f"exceeded max_quota_waits ({max_quota_waits}): {reason}"
                    print(
                        f"[{utc_now()}] QUOTA STOP {team} r{number} [{model}] "
                        f"exceeded max_quota_waits={max_quota_waits}: {reason}",
                        flush=True,
                    )
                    break
                quota_waits += 1
                base_wait = DEFAULT_QUOTA_WAIT_SECONDS if wait_s is None else int(wait_s)
                sleep_s = base_wait + QUOTA_WAIT_BUFFER_SECONDS + (cpu % 8) * 15
                wake_utc = datetime.fromtimestamp(time.time() + sleep_s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                print(
                    f"[{utc_now()}] QUOTA WAIT {team} r{number} [{model}] "
                    f"(wait #{quota_waits}/{max_quota_waits}, reset={wait_s}s, sleeping {sleep_s}s until ~{wake_utc}): {reason}",
                    flush=True,
                )
                with log_path.open("a", encoding="utf-8") as logf:
                    logf.write(
                        f"\n=== QUOTA WAIT {utc_now()} wait={quota_waits}/{max_quota_waits} "
                        f"sleep={sleep_s}s wake_utc={wake_utc} reason={reason} ===\n"
                    )
                time.sleep(sleep_s)
                continue

            print(
                f"[{utc_now()}] {team} r{number} attempt {attempt} needs repair "
                f"(rc={rc}, dt={dt:.0f}s): {struct_failures[:2]}",
                flush=True,
            )
            attempt += 1
            time.sleep(5)

        if fastfailed:
            record = {
                "schema": "top40-v64-hermes-round-v1",
                "team": team,
                "family": family,
                "round": number,
                "model": model,
                "effort": effort,
                "provider": "alibaba",
                "transport": "hermes",
                "stage": str(stage),
                "cpu": cpu,
                "attempts": attempts,
                "quota_waits": quota_waits,
                "gateway_fastfail": True,
                "measured": False,
                "reason": "gateway_fastfail: harness exited quickly with an empty lane (see breaker log)",
                "research_seconds": round(total_research_s, 1),
                "structural_ok": False,
                "structural_failures": struct_failures,
                "completed_at": utc_now(),
            }
            record_path.write_text(json.dumps(record, indent=2, sort_keys=True, default=str) + "\n")
            summary["rounds"][str(number)] = record
            continue

        if quota_aborted:
            record = {
                "schema": "top40-v64-hermes-round-v1",
                "team": team,
                "family": family,
                "round": number,
                "model": model,
                "effort": effort,
                "provider": "alibaba",
                "transport": "hermes",
                "stage": str(stage),
                "cpu": cpu,
                "attempts": attempts,
                "quota_waits": quota_waits,
                "quota_exhausted": True,
                "quota_reason": quota_reason,
                "measured": False,
                "reason": f"quota_exhausted: {quota_reason}",
                "research_seconds": round(total_research_s, 1),
                "structural_ok": False,
                "structural_failures": struct_failures,
                "completed_at": utc_now(),
            }
            record_path.write_text(json.dumps(record, indent=2, sort_keys=True, default=str) + "\n")
            summary["rounds"][str(number)] = record
            print(
                f"[{utc_now()}] PAUSE {team} at r{number}/{rounds} [{family} | {model}] "
                f"due to quota exhaustion ({quota_reason}) — stopping team cleanly",
                flush=True,
            )
            break

        measure_res = measure_serialized(
            release_path, stage, team, number, log_path, training_mount=training_mount
        )
        record = {
            **measure_res,
            "schema": "top40-v64-hermes-round-v1",
            "team": team,
            "family": family,
            "round": number,
            "model": model,
            "effort": effort,
            "provider": "alibaba",
            "transport": "hermes",
            "stage": str(stage),
            "cpu": cpu,
            "attempts": attempts,
            "quota_waits": quota_waits,
            "research_seconds": round(total_research_s, 1),
            "structural_ok": struct_ok,
            "structural_failures": struct_failures,
            "completed_at": utc_now(),
        }
        record_path.write_text(json.dumps(record, indent=2, sort_keys=True, default=str) + "\n")
        summary["rounds"][str(number)] = record

        sh = record.get("sharpe")
        dev = record.get("development_sharpe")
        sh_s = "n/a" if sh is None else f"{sh:+.2f}"
        dev_s = "n/a" if dev is None else f"{dev:+.2f}"
        print(
            f"[{utc_now()}] DONE  {team} r{number}/{rounds} [{family} | {model}] "
            f"status={record.get('status')} Sh={sh_s} dev={dev_s} "
            f"wf_all_pass={record.get('walk_forward_all_pass')} worst_reg={record.get('worst_regime')} "
            f"crises={record.get('crises_passed')}/{record.get('crises_total')}(fail={record.get('crises_failed')}) "
            f"research={total_research_s/60:.1f}m measure={record.get('measure_seconds', 0):.0f}s",
            flush=True,
        )
    return summary


ALLOWED_HERMES_MODELS = {
    (model, "max")
    for model in (
        "auto",
        "qwen3.8-max",
        "qwen3.7-plus",
        "qwen3.8-flash",
        "deepseek-v4-pro",
        "glm-5.4",
    )
}

# V64 per-round feedback: 9-scenario cross-class fast set + organizer stress draw ledger.
FAST_STRESS_SCENARIOS = [
    "synth_prolonged_bear",
    "synth_flash_crash_cascade",
    "synth_whipsaw_v_reversal",
    "synth_extended_chop",
    "synth_liquidity_crunch_3x",
    "synth_mirrored_bear_tape",
    "synth_grinding_altcoin_winter",
    "synth_carry_unwind_stagflation",
    "synth_real_episode_splice",
    # V64: P3 grinding-bear signature tape + P6 rally suite (curves ship in feedback).
    "synth_deadcat_grind",
    "synth_broad_momentum_rally",
    "synth_v_reversal_rebound",
    "synth_alt_season_rotation",
    "synth_liquidity_refill_bull",
]


def stress_draw(release_path: Path, team: str, number: int) -> int:
    """Deterministic organizer-side stress draw per (release, team, round). The draw re-rolls
    victims/anchors inside the scenarios; it is never shown to the team (aggregate-only feedback),
    and the ledger makes every published verdict reproducible."""
    digest = hashlib.sha256(
        f"top40-v64-stress|{release_path.name}|{team}|r{number}".encode()
    ).hexdigest()
    return int(digest[:6], 16)


def main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, type=Path)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--round-timeout", type=int, default=None, help="per-round wall timeout seconds (default: design active_seconds)")
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--teams", default=None, help="comma-separated subset of teams (default: all 12)")
    parser.add_argument("--max-round", type=int, default=None, help="optional cap on round number (default: design rounds)")
    parser.add_argument("--max-quota-wait", type=int, default=MAX_ROLLING_QUOTA_WAIT_SECONDS, help="max seconds to sleep for rolling 429 quota reset before stopping team")
    parser.add_argument("--max-quota-waits", type=int, default=6, help="max rolling quota waits per round")
    parser.add_argument("--skip-preflight", action="store_true", help="skip the host gateway probe (only for resume runs)")
    args = parser.parse_args(argv[1:])

    release_path = args.release.resolve()
    release = load_release(release_path)
    design = release.design
    assignments = design["roster"]["assignments"]
    assignment_map = {}
    for a in assignments:
        pair = (a["model"], a["reasoning_effort"])
        if a["provider"] != "alibaba" or a.get("transport") != "hermes" or pair not in ALLOWED_HERMES_MODELS:
            raise SystemExit(f"release roster mismatch for {a['team']}: {a}")
        assignment_map[a["team"]] = a

    for p in (HERMES_LAUNCHER, HERMES_AGENT, HERMES_TOOLS, ALIBABA_PLUGIN_SRC):
        if not p.exists():
            raise SystemExit(f"required Hermes runtime path missing: {p}")
    api_key = host_alibaba_key()
    round_timeout = args.round_timeout or int(design["research_budget"]["active_seconds_per_round"])

    all_teams = [a["team"] for a in assignments]
    family_map = templates.assign_families(all_teams)
    selected = [t.strip() for t in args.teams.split(",") if t.strip()] if args.teams else all_teams
    for t in selected:
        if t not in family_map:
            raise SystemExit(f"unknown team: {t}")

    kit, training_mount = ensure_shared_mounts(release_path)
    team_homes = {t: ensure_team_hermes_home(t, api_key) for t in selected}

    if not args.skip_preflight:
        gateway_probe(api_key, [assignment_map[t]["model"] for t in selected])

    rounds = min(int(design["research_budget"]["rounds"]), args.max_round) if args.max_round else int(design["research_budget"]["rounds"])
    release_short = release.identity[:8]
    model_counts = {}
    for t in selected:
        m = assignment_map[t]["model"]
        model_counts[m] = model_counts.get(m, 0) + 1

    print(
        f"=== V64 BLIND ALL-AUTO (HERMES + STRESS-LAB) TOURNAMENT START {utc_now()} ===\n"
        f"  release:     {release_path}\n"
        f"  identity:    {release.identity}\n"
        f"  teams:       {len(selected)} ({', '.join(selected)})\n"
        f"  models:      {model_counts}\n"
        f"  transport:   hermes (pinned Hermes CLI, per-team isolated HERMES home)\n"
        f"  rounds:      {rounds} x {round_timeout}s\n"
        f"  concurrency: {args.concurrency}\n"
        f"  kit:         {kit}\n"
        f"  training:    {training_mount}\n",
        flush=True,
    )

    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        future_map = {}
        for team in selected:
            cpu = RESEARCH_CPUS[all_teams.index(team) % len(RESEARCH_CPUS)]
            a = assignment_map[team]
            fut = pool.submit(
                run_team_all_rounds,
                release_path=release_path,
                release_short=release_short,
                team=team,
                family=family_map[team],
                model=a["model"],
                effort=a["reasoning_effort"],
                scope=native.RESEARCH_SCOPES[team],
                kit=kit,
                training_mount=training_mount,
                team_home=team_homes[team],
                rounds=rounds,
                cpu=cpu,
                round_timeout=round_timeout,
                max_retries=args.max_retries,
                max_quota_wait=args.max_quota_wait,
                max_quota_waits=args.max_quota_waits,
            )
            future_map[fut] = team
        for fut in concurrent.futures.as_completed(future_map):
            team = future_map[fut]
            try:
                results[team] = fut.result()
            except Exception as exc:
                print(f"[{utc_now()}] ERROR {team}: {type(exc).__name__}: {exc}", flush=True)
                results[team] = dict(team=team, error=f"{type(exc).__name__}: {exc}")

    print(f"\n=== V64 IS RESEARCH COMPLETE {utc_now()} ===", flush=True)
    if FIELD_STOP.is_set():
        print(
            f"[{utc_now()}] FIELD STOPPED by gateway breaker (fast-fails: {_FASTFAIL_COUNT['n']}); "
            "fix the gateway, then re-run the same command to resume unmeasured rounds",
            flush=True,
        )
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
