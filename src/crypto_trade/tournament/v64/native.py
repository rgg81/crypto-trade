"""Sequential blind V14 native sessions on the retained clock and transport lifecycle.

The shared coordinator is used only for process/time/usage recovery. V14 owns preregistration,
all feedback, candidate admission and closure. No source or successful receipt is inherited.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import shutil
import tempfile
import time
import traceback
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import runtime
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.budgets import InferenceAdmissionRefused
from crypto_trade.tournament.v9.coordinator import ResearchCoordinator as Lifecycle
from crypto_trade.tournament.v9.coordinator import (
    _synchronize_clock_credit,
    _verified_frozen_local_close,
)
from crypto_trade.tournament.v9.host import TeamDispatcher
from crypto_trade.tournament.v9.ipc_mailbox import MailboxServer
from crypto_trade.tournament.v10.native_ledger import NativeLedger as SharedNativeLedger

from .evidence import _read, _write_once
from .paths import private_root
from .policy import engine_policy
from .qualification import verify_report
from .runtime import ROOT, require_runtime

TERMINAL = {"finished", "stopped_no_submission", "no_completed_main"}
RESEARCH_SCOPES = {
    # Aligned 1-to-1 with templates.assign_families(team-01..team-12), mutually orthogonal
    # horizons/features/crisis guards across all 12 Neon teams:
    # trend: team-01, team-06, team-11
    # neutral_relative_value: team-02, team-07, team-12
    # carry: team-03, team-08
    # regime_gated_mean_reversion: team-04, team-09
    # convex_vol_breakout: team-05, team-10
    "team-01": (
        "Trend (BTC-residualized idiosyncratic momentum + regime-adaptive orderflow): capture "
        "medium-horizon BTC-residual trends with strict crash/bear neutrality (zero net tilt outside "
        "confirmed broad uptrends), acute crash de-risking, and dual-window vol targeting."
    ),
    "team-02": (
        "Neutral relative value (short-horizon liquidity provision & VWAP dislocation): strictly dollar- "
        "and BTC-beta-orthogonal cross-sectional book combining 24h-72h quote-VWAP mean reversion with "
        "Amihud depth improvement so chop and bear markets earn liquidity premia without directional drag."
    ),
    "team-03": (
        "Carry (trend-confirmed funding carry with bear-flip & short-squeeze shield): harvest vol-adjusted "
        "8h funding carry ONLY when price trend confirms asset health (vetoing falling-knife bear funding "
        "inversions and crowded-short squeezes), sized by downside semivolatility and factor-health throttling."
    ),
    "team-04": (
        "Regime-gated mean reversion (volatility-regime & trend-vetoed multi-day reversal): fade extreme "
        "3d-7d residual dislocations ONLY inside non-trending, non-crash regimes; flatten aggressively "
        "during acute cascades and prolonged bear downtrends so falling knives are never caught."
    ),
    "team-05": (
        "Convex vol breakout (compression-to-expansion Donchian/range breakout + calm-regime carry): "
        "harvest directional breakouts out of multi-week volatility squeezes with asymmetric convex payoff "
        "in stress spikes, paired with low-turnover baseline dispersion participation in calm tapes."
    ),
    "team-06": (
        "Trend (multi-horizon time-series + cross-sectional trend with causal factor-momentum guard): "
        "combine fast/slow trend t-statistics and throttle gross dynamically whenever the trend factor's "
        "own trailing weekly returns turn negative (protecting against V-bottom whipsaws and chop)."
    ),
    "team-07": (
        "Neutral relative value (factor-orthogonal statistical arbitrage & multi-scale beta-neutral RV): "
        "orthogonalize cross-sectional signals against market and realized-volatility factors to isolate "
        "pure idiosyncratic mean-reversion/dispersion alpha with ultra-low beta across bear and bull tapes."
    ),
    "team-08": (
        "Carry (funding term-structure slope & crowding unwind protection): trade cross-sectional funding "
        "acceleration and persistence rather than raw level, cutting exposure automatically during adverse "
        "funding inversions and market liquidity droughts with strict 2x/3x-cost turnover discipline."
    ),
    "team-09": (
        "Regime-gated mean reversion (intraday-to-weekly volume-exhaustion reversal with bleed filter): "
        "fade climax volume exhaustion relative to BTC while explicitly blocking persistent multi-week "
        "losers, high-vol crashes, and sustained bear cascades via causal crash_de_risk_scale."
    ),
    "team-10": (
        "Convex vol breakout (vol-of-vol regime switch & crisis-protective defensive trend overlay): "
        "shift smoothly between low-vol cross-sectional continuation and high-vol defensive/crisis breakout "
        "exposure so sudden crashes and V-reversals preserve equity with tight vol-scaled stops."
    ),
    "team-11": (
        "Trend (volume-expansion leader-laggard divergence with defensive bear rotation): capture "
        "persistent volume-confirmed leader-laggard divergence during healthy expansions while rotating "
        "smoothly into strictly market-neutral defensive orderflow persistence during crashes, bears, and chop."
    ),
    "team-12": (
        "Neutral relative value (microstructure orderflow persistence & cross-sectional dispersion RV): "
        "construct a high-breadth, zero-beta book from multi-scale taker-buy imbalance, trade-size intensity, "
        "and residual dispersion with tight turnover deadbands that survive 3x-cost liquidity crunches."
    ),
}


def role_prompt(role, policy, number=1):
    if role not in ("researcher", "engineer", "reviewer"):
        raise ValueError("unknown V14 participant role")
    continuation = (
        ""
        if number == 1
        else (
            "CONTINUATION: /work/lane/previous-round holds your own work from the previous\n"
            "round - strategy.py, configuration.json, registration.json, comparators.json,\n"
            "robustness.json and the feedback file of every evaluation you ran. Read that\n"
            "feedback first: it names the checks you failed and the effects you measured.\n"
            "Copy your files into /work/lane and improve them. Do not restart from the\n"
            "template unless you deliberately discard the earlier work.\n"
            "\n"
        )
    )
    return (
        "You are an isolated research team in a blind crypto perpetuals tournament.\n"
        "Your workspace is /work/lane. The reviewed kit is /work/kit and the authorized\n"
        "training mount is /work/data/training. A round is 90 minutes of wall time.\n"
        "\n"
        "HOW A ROUND WORKS, exactly: you work in /work/lane. When the round ends the host\n"
        "measures whatever is in the lane - strategy.py together with configuration.json -\n"
        "using the same engine and the same gates as every other team, and writes\n"
        "feedback.md and feedback.json into the lane. Nothing else is required of you: no\n"
        "command must be run, nothing must be submitted, and nothing can be refused. Your\n"
        "files are the entry.\n"
        "\n"
        "EVERY ROUND MUST ADD SOMETHING. The host keeps every book you leave behind and scores\n"
        "you on your best round, so resubmitting a book you have already measured cannot\n"
        "improve your result: it scores what it scored before and the round is spent. Round 1\n"
        "has no previous book. From round 2 on, your files must be materially different from\n"
        "the last round's - a different hypothesis, a different construction of the same\n"
        "hypothesis, a more robust version of the same book, or a defect from your feedback\n"
        "repaired. If your best idea survives a round unchanged, say so in your notes and\n"
        "spend the round testing the next idea instead.\n"
        "\n"
        "USE THE BUDGET, DO NOT MERELY SPEND SOME OF IT. A round does not end when you have an\n"
        "answer; it ends when you stop working, and the clock is a budget rather than a target,\n"
        "so time you leave unused is lost rather than banked for a later round. Once your\n"
        "candidate is in place, keep going: probe the neighbours of its parameters, build the\n"
        "alternative that should fail the same test, run it at doubled costs, and check the\n"
        "falsifier you declared in your notes. A book that survives that is worth more than one\n"
        "that was merely finished, and because the host scores your best round, an experiment\n"
        "that fails costs you nothing except time you were already given. If you have genuinely\n"
        "run out of distinct ideas, say so in NOTES.md and stop - that is a real answer, and a\n"
        "fabricated fourth variant is not.\n"
        "\n"
        "MEASURE AS OFTEN AS YOU LIKE, BUT MEASURE LOCALLY. The training mount is real data\n"
        "and the kit carries the SDK the host itself uses. Write your own backtest script\n"
        "and run it as many times as you want, for free, in seconds to minutes. That is how\n"
        "you should explore: a hundred local runs cost less than one host replay.\n"
        "\n"
        "THE HOST'S OWN ENGINE is available and optional: `t14 simulate` and `t14 evaluate`\n"
        "give per-fold results and the control comparisons, but each host replay costs 7-15\n"
        "minutes of the single core this tournament runs on. Use them rarely and\n"
        "deliberately - at most once per round, on the candidate you actually believe in.\n"
        "The end-of-round measurement happens whether or not you use them.\n"
        "\n"
        + continuation
        + "WHAT TO DO IN THIS ROUND\n"
        "1. Round 1: copy strategy.py and configuration.json from /work/kit/templates/.\n"
        "   Later rounds: copy both from /work/lane/previous-round/ and read feedback.md\n"
        "   there first - it states your measured numbers and every failed check.\n"
        "2. Read /work/kit/docs/WORKFLOW.md, then API.md and GENERALIZATION.md once.\n"
        "3. Inspect the mount with the t14data helper and form one falsifiable economic\n"
        "   thesis about these perpetuals.\n"
        "4. Implement it in /work/lane/strategy.py. Selection must come from ctx.universe:\n"
        "   never write a ticker, an ISO date or an epoch number in the source, or the host\n"
        "   refuses the source before measuring it.\n"
        "5. Iterate with your own backtest until the numbers satisfy you, then leave the\n"
        "   best version as /work/lane/strategy.py and /work/lane/configuration.json.\n"
        "\n"
        "WHAT THE HOST WILL TELL YOU: net Sharpe, the development-year Sharpe, drawdown,\n"
        "recovery duration, turnover, cost, the positive-fold count and every failed check.\n"
        "It will also remind you that a book passing its own gates is not a signal: a book\n"
        "can look excellent and still lose to simply holding the market, which is exactly\n"
        "what separates a strategy from beta. docs/GENERALIZATION.md states the control\n"
        "and the resolution of the measurement - read it before you decide what to chase.\n"
        "\n"
        "Rules: no network, no language-model calls during trading, never read another\n"
        "team's files or organizer files, and never invent performance numbers - only the\n"
        "host measures what is real.\n"
    )


class NativeLedger(SharedNativeLedger):
    def __init__(self, service):
        self.service = service
        self.bounds = service.organizer.design["research_budget"]
        super().__init__(service.organizer.ledger, service.number)

    def reset_untouched_round(self, team, number):
        """Forward to the core ledger; this wrapper only delegates."""
        return self.core.reset_untouched_round(team, number)

    def round_closed(self, team, number):
        return self.core.round_closed(team, number)

    def preregister(self, team, specification):
        return self.service.organizer.preregister(team, self.number, specification)

    def _stopped(self, team):
        return (self.service.root / "stops" / (team + ".json")).is_file()

    def status(self, team):
        value = super().status(team)
        with self.transaction() as db:
            value["configurations_used"] = db.execute(
                "SELECT count(DISTINCT identity) FROM tickets WHERE team=?", (team,)
            ).fetchone()[0]
        registered = self.service.organizer.root / "preregistrations" / team / str(self.number)
        value["preregistered"] = registered.is_dir() and any(registered.glob("*.json"))
        if self._stopped(team):
            value["frozen"] = True
        return value

    def admit_inference(self, team, request_id, **options):
        if self._stopped(team):
            raise InferenceAdmissionRefused("research_closed", remaining_tokens=None)
        input_limit = self.bounds["request_input_token_bound"]
        output_limit = self.bounds["request_output_token_bound"]
        if input_limit is None or output_limit is None:
            raise InferenceAdmissionRefused("unqualified_request_bounds", remaining_tokens=None)
        if options["input_bound"] > input_limit or options["maximum_output"] > output_limit:
            raise InferenceAdmissionRefused("per_request_bound", remaining_tokens=None)
        prepare = options.get("prepare_input")
        if prepare is not None:

            def bounded(context):
                measured = prepare(context)
                if measured > input_limit:
                    raise InferenceAdmissionRefused("per_request_bound", remaining_tokens=None)
                return measured

            options["prepare_input"] = bounded
        return super().admit_inference(team, request_id, **options)


MAXIMUM_REFUSAL = 320
REFUSAL_TEXT = re.compile(r"^[A-Za-z0-9 ,;:'\"`()._\-!?%]+$")
REFUSAL_DIGEST = re.compile(r"[0-9a-f]{32,}")
# A path, a shell expansion, JSON braces or a format string cannot reach the participant.
REFUSAL_FORBIDDEN = ("/", "\\", "{", "}", "[", "]", "<", ">", "$", "@", "#", "|", "&", "~", "*")
REFUSAL_TOKENS = ("top40", "private", "state", "crypto_trade", "calibration")


def participant_reason(error):
    """Return an actionable reason for a participant-correctable refusal, else `invalid_request`.

    Every authored validation message in the tournament is prose aimed at the participant
    ("predeclare ablation, risk-matched simple and negative controls"). The mailbox replaces all
    of them with one opaque code, so a blind agent cannot tell which rule it broke, retries the
    same mistake, and falls back to its own backtest. That is how a real round was lost.

    The safety property is not "lowercase", it is: the text must not be able to describe the
    host. Only `ValueError` is discussable - `KeyError`/`TypeError` mean an organizer defect.
    """
    if not isinstance(error, ValueError):
        return "invalid_request"
    text = " ".join(str(error).split())
    if not text:
        return "invalid_request"
    if len(text) > MAXIMUM_REFUSAL:
        head = text[:MAXIMUM_REFUSAL]
        cut = max(head.rfind(". "), head.rfind("; "))
        if cut < 40:
            return "invalid_request"
        text = text[: cut + 1]
    if any(token in text for token in REFUSAL_FORBIDDEN):
        return "invalid_request"
    if REFUSAL_DIGEST.search(text.lower()):
        return "invalid_request"
    if any(token in text.lower() for token in REFUSAL_TOKENS):
        return "invalid_request"
    if not REFUSAL_TEXT.fullmatch(text):
        return "invalid_request"
    return text


class Dispatcher(TeamDispatcher):
    def __init__(self, service, team):
        super().__init__(service, team)
        self._reason = None

    def dispatch(self, data, **options):
        """Re-attach the authored reason to the fixed error vocabulary.

        The response envelope keeps its shape and its code; this only adds `reason`, which the
        participant CLI prints. When nothing safe can be said, the response is unchanged.
        """
        self._reason = None
        response = super().dispatch(data, **options)
        if (
            isinstance(response, dict)
            and response.get("error") == "invalid_request"
            and self._reason
        ):
            response = {**response, "reason": self._reason}
        return response

    def operation(self, message):
        try:
            return self._operation(message)
        except (ValueError, UnicodeError) as error:
            # Organizer-only diagnostics. The participant still receives only the fixed
            # error vocabulary; this records *why* so a refusal is never a dead end.
            self._reason = participant_reason(error)
            self._diagnose(message, error)
            raise
        except (TypeError, KeyError) as error:
            # A TypeError or KeyError is our bug, never the participant's: reporting it as an
            # invalid_request told a team its submission was malformed when the host was broken.
            self._incident(message, error)
            raise
        except Exception as error:
            # Anything else is an organizer defect. The mailbox reports only
            # "organizer_incident", so without this the traceback is destroyed and the
            # participant is told nothing while the round is lost.
            self._incident(message, error)
            raise

    def _incident(self, message, error):
        try:
            record = dict(
                schema="top40-v64-host-incident-v1",
                at=time.time(),
                team=self.team,
                round=self.service.number,
                operation=message.get("operation"),
                keys=sorted(message),
                error=f"{type(error).__name__}: {error}",
                traceback=traceback.format_exc()[-8000:],
            )
            path = self.service.root / "diagnostics" / "host-incidents.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with path.open("a") as stream:
                stream.write(json.dumps(record, sort_keys=True, allow_nan=False) + "\n")
        except Exception:
            pass

    def _diagnose(self, message, error):
        try:
            record = dict(
                schema="top40-v64-host-diagnostic-v1",
                at=time.time(),
                team=self.team,
                round=self.service.number,
                operation=message.get("operation"),
                keys=sorted(message),
                error=f"{type(error).__name__}: {error}",
                question=message.get("question"),
                # Refusals are organizer-visible only; keeping the traceback means a refusal is
                # diagnosable without reproducing the round.
                traceback=traceback.format_exc()[-6000:],
            )
            path = self.service.root / "diagnostics" / "host-refusals.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with path.open("a") as stream:
                stream.write(json.dumps(record, sort_keys=True, allow_nan=False) + "\n")
        except Exception:
            pass

    def _operation(self, message):
        service, team = self.service, self.team
        operation = message.get("operation")
        if operation == "budget" and set(message) == {"operation"}:
            return service.ledger.status(team)
        if operation == "preregister" and set(message) == {"operation", "registration"}:
            return service.organizer.preregister(team, service.number, message["registration"])
        if operation == "handoff" and set(message) == {"operation", "role", "message"}:
            service.ledger.handoff(team, message["role"], message["message"])
            return dict(queued=True)
        if operation == "stop" and set(message) == {"operation", "reason"}:
            reason = message["reason"]
            if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 4096:
                raise ValueError("a specific bounded stopping reason is required")
            service.organizer.ledger.check_active(team, service.number)
            _write_once(
                service.root,
                "stops/" + team + ".json",
                dict(
                    schema="top40-v64-voluntary-stop-v1",
                    team=team,
                    round=service.number,
                    reason=reason,
                    at=time.time(),
                    original_limits_preserved=True,
                ),
            )
            return dict(stop_requested=True, reason=reason)
        if operation == "freeze" and set(message) == {"operation", "identity"}:
            return service.organizer.freeze(team, service.number, message["identity"])
        if operation == "simulate" and set(message) == {
            "operation",
            "source",
            "configuration",
        }:
            source = message["source"]
            if not isinstance(source, str) or not 0 < len(source.encode()) <= 262_144:
                raise ValueError("source exceeds the reviewed envelope")
            configuration = message["configuration"]
            if not isinstance(configuration, dict):
                raise ValueError("an exact configuration object is required")
            remaining = service.organizer.ledger.remaining_round_seconds(team, service.number)
            measured = len(list((service.root / "simulations" / team).glob("*.json")))
            refusal = simulation_refusal(
                remaining, measured, evaluation_estimate(service, team)
            )
            if refusal:
                raise ValueError(refusal)
            # The snapshot layer opens a *path*. Passing the text here made os.open raise
            # "File name too long", which the mailbox could only report as organizer_incident.
            with tempfile.TemporaryDirectory(prefix="v14-upload-", dir=service.root) as temporary:
                path = Path(temporary) / "main.py"
                path.write_text(source)
                return service.organizer.simulate(team, service.number, path, configuration)
        if operation == "evaluate" and set(message) == {
            "operation",
            "source",
            "configuration",
            "registration",
            "comparators",
            "robustness",
            "question",
        }:
            question = message["question"]
            if not isinstance(question, str) or not 1 <= len(question.strip()) <= 4096:
                raise ValueError("every request must state what it will learn or falsify")
            comparators, variants = message["comparators"], message["robustness"]
            if not isinstance(comparators, dict) or not isinstance(variants, list):
                raise ValueError("exact comparator and parameter source bundles are required")
            with tempfile.TemporaryDirectory(prefix="v14-upload-", dir=service.root) as temporary:
                root = Path(temporary)

                def source_bundle(item, name):
                    if not isinstance(item, dict) or set(item) != {"source", "configuration"}:
                        raise ValueError("source and configuration are required")
                    source = item["source"]
                    if not isinstance(source, str) or not 0 < len(source.encode()) <= 262_144:
                        raise ValueError("source exceeds the reviewed envelope")
                    path = root / (name + ".py")
                    path.write_text(source)
                    return dict(source=path, configuration=item["configuration"])

                main = source_bundle(
                    {key: message[key] for key in ("source", "configuration")}, "main"
                )

                def control_bundle(item, name):
                    # A control carries its source only. The host applies the main configuration,
                    # so the comparison differs in the signal alone.
                    if not isinstance(item, dict) or set(item) != {"source"}:
                        raise ValueError(
                            "each comparator requires exactly its source; the host runs every "
                            "control with your main configuration"
                        )
                    source = item["source"]
                    if not isinstance(source, str) or not 0 < len(source.encode()) <= 262_144:
                        raise ValueError("source exceeds the reviewed envelope")
                    path = root / (name + ".py")
                    path.write_text(source)
                    return dict(source=path)

                controls = {
                    key: control_bundle(value, "control-" + str(i))
                    for i, (key, value) in enumerate(comparators.items())
                }
                robustness = [
                    source_bundle(value, "variant-" + str(i)) for i, value in enumerate(variants)
                ]
                try:
                    _write_once(
                        service.root,
                        "questions/" + team + "/" + digest(message) + ".json",
                        dict(question=question, request=digest(message), at=time.time()),
                    )
                except FileExistsError:
                    # Retrying an identical request is legitimate - a participant whose first
                    # attempt died on an organizer fault must be able to try again. The record
                    # is keyed by the message digest, so an existing file is the same request
                    # and the immutable record already holds it. Raising here turned every retry
                    # into an unexplained organizer_incident and cost a whole round.
                    pass
                try:
                    result = service.organizer.evaluate(
                        team,
                        service.number,
                        main["source"],
                        main["configuration"],
                        message["registration"],
                        comparators=controls,
                        robustness=robustness,
                    )
                except Exception:
                    # A failed evaluation produced no feedback, so releasing its plan reveals
                    # nothing. Leaving it pending refused every later attempt in every round.
                    service.organizer.ledger.abandon_pending_plan(team, service.number)
                    raise
            numerical = verify_report(
                service.organizer.numerical_report_path(team, result["identity"]),
                binding=result["binding"],
            )
            # Private artifact paths and host registry details never enter participant feedback.
            feedback = {
                key: result[key]
                for key in (
                    "identity",
                    "numerical_status",
                    "eligible_for_outer",
                    "robustness",
                    "performance_evidence",
                )
            }
            feedback.update(
                mechanism={
                    key: result["mechanism"][key]
                    for key in ("eligibility", "comparisons", "components", "reviews")
                },
                scenarios=numerical["scenarios"],
                stresses={
                    key: {name: value[name] for name in ("status", "checks", "evidence_kind")}
                    for key, value in numerical["stresses"].items()
                },
            )
            feedback["robustness_detail"] = robustness_feedback(service, team, result)
            return feedback
        raise ValueError("unknown V14 participant operation")


EVALUATION_REPLAYS = 8  # main, three comparators, four robustness variants
EVALUATION_SECONDS = 2760  # floor: 8 replays at the 4.5 min seen on an idle host, plus reviews


def evaluation_estimate(service, team):
    """How long a complete evaluation will take here, measured rather than assumed.

    Replay cost is not constant: 4.5 minutes on an idle host, 8.6 minutes with the machine
    loaded, and up to 15 minutes for a single variant. A fixed 46-minute constant let the guard
    stay silent while an evaluation that actually needed 63 minutes ran past the deadline, which
    is how rounds 1 and 2 of release f48cdacd ended with no assessment.
    """
    durations = []
    for directory in service.root.glob(f"numerical/{team}/*/"):
        stamps = [path.stat().st_mtime for path in directory.rglob("*") if path.is_file()]
        if len(stamps) > 1 and max(stamps) - min(stamps) > 30:
            durations.append(max(stamps) - min(stamps))
    if len(durations) < 2:
        return EVALUATION_SECONDS
    durations.sort()
    median = durations[len(durations) // 2]
    # 25% headroom: the slowest replay of a set is routinely double the median
    estimate = int(median * EVALUATION_REPLAYS * 1.25)
    # A round must still leave room to think: an estimate longer than the round would block
    # every simulation from the first candidate onward and make the round pointless.
    try:
        ceiling = int(service.organizer.ledger.limits.round_seconds - 1200)
    except Exception:
        ceiling = estimate
    return max(EVALUATION_SECONDS, min(estimate, ceiling))


def simulation_refusal(remaining, measured, estimate=EVALUATION_SECONDS):
    """A late simulation costs the whole round, so protect the evaluation window.

    A complete hosted evaluation runs eight replays of the training window plus two reviews.
    Rounds 2 and 3 were lost because the team simulated until minute 54 and 58 of a 90-minute
    round: the evaluation could not finish, so the round produced no assessment and the team
    learned nothing.

    A team with nothing measured is never blocked: refusing then would leave it with no candidate
    it is allowed to evaluate, which is worse than a late evaluation.
    """
    commit = estimate + 300  # the evaluation plus one last simulation
    if measured and remaining < commit:
        return (
            "the round clock cannot fit another simulation: a complete hosted evaluation takes "
            f"about {estimate / 60:.0f} minutes here (eight replays measured on this host) and "
            f"{remaining / 60:.0f} minutes remain. You have {measured} measured candidate(s). "
            "Call `t15 evaluate` now with the exact source and configuration you simulated; a "
            "candidate that is never evaluated is discarded and the round teaches you nothing."
        )
    return None


def robustness_feedback(service, team, result):
    """Per-variant detail a team can act on: which checks failed, and the phase economics.

    A bare "failed" per variant told a team nothing it could act on: it could not tell fold
    breadth from a drawdown breach. ``numerical_report_path`` returns a PATH, so it must be read
    with ``verify_report`` before any field is touched.
    """
    detail = {}
    for identity in result["robustness"]:
        entry = result["numerical_reports"][identity]
        report = verify_report(
            service.organizer.numerical_report_path(team, identity),
            binding=entry["binding"],
        )
        scenario = report["scenarios"]["cost-1.0"]
        generalization = scenario.get("generalization") or {}
        detail[identity] = dict(
            status=result["robustness"][identity],
            failing_checks=sorted(
                name
                for name, passed in (generalization.get("checks") or {}).items()
                if not passed
            ),
            qualifying_fold_fraction=generalization.get("qualifying_fold_fraction"),
            phases={
                name: dict(
                    net_sharpe=phase.get("net_sharpe"),
                    net_return=phase.get("net_return"),
                    maximum_hourly_drawdown=phase.get("maximum_hourly_drawdown"),
                )
                for name, phase in (scenario.get("phases") or {}).items()
            },
        )
    return detail


class RoundService:
    def __init__(self, organizer, number):
        self.organizer, self.number = organizer, number
        self.root = private_root(
            organizer.root / "native-rounds" / str(number), synthetic=organizer.synthetic
        )
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.synthetic = organizer.synthetic
        self.worker = organizer.worker
        self.ledger = NativeLedger(self)

    def mailbox(self, endpoint, team):
        if endpoint.namespace != "t36":
            raise ValueError("V14 research requires its own host mailbox")
        return MailboxServer(endpoint, self, team, dispatcher=Dispatcher)


@dataclasses.dataclass(frozen=True)
class Activation:
    release: Path
    authorization: Path
    policy: object
    number: int

    def verify(self, service, spec):
        from .release import require_admission
        from .workspace import verify_stage

        if type(service) is not RoundService or service.synthetic or self.number != service.number:
            raise PermissionError(
                "V14 native activation requires the actual authorized research round"
            )
        # Compare release by path identity: the organizer stores the prepared release path.
        if Path(service.organizer.release) != self.release:
            raise PermissionError("V14 native policy or prepared release changed")
        if self.policy != engine_policy(
            service.organizer.design, team=spec.team
        ):
            raise PermissionError("V14 native policy or prepared release changed")
        result = require_admission(
            self.release, self.authorization, team=spec.team, binding=service.organizer.context
        )
        verify_stage(spec, design=service.organizer.design, number=service.number)
        return result


class ResearchCoordinator(Lifecycle):
    def __init__(self, service, *, activation, toolchain, cli, venv, evidence_root):
        super().__init__(
            service,
            toolchain=toolchain,
            cli=cli,
            venv=venv,
            evidence_root=evidence_root,
            launch=self._launch,
        )
        self.activation = activation
        self.policy = activation.policy
        self.budget_seconds = service.ledger.limits.round_seconds
        self.maximum_attempts = 6

    def run(self, specs, *, decision):
        """V14 native research round execution."""
        from .release import require_admission
        require_runtime()
        if self.service.synthetic:
            raise ValueError("synthetic service cannot activate real teams")
        results = {}
        for team, spec in specs.items():
            if team != spec.team:
                raise ValueError("team stage identities differ")
            decision.verify(self.service, spec)
            results[team] = self.run_team(spec)
            if results[team]["status"] not in TERMINAL:
                break
        return results

    def _launch(self, request, spec, **options):
        self.activation.verify(self.service, spec)
        return runtime.launch(request, spec, **options, v16_activation=self.activation)

    def _clock_path(self, spec):
        return (
            self.service.organizer.root
            / "native-clocks"
            / str(self.service.number)
            / (spec.team + ".json")
        )

    def _prompt(self, role, held, resumed):
        from . import templates

        teams = [a["team"] for a in self.service.organizer.design["roster"]["assignments"]]
        family = templates.assign_families(teams).get(self.team, "")
        return (
            role_prompt(role, self.policy, self.service.number)
            + (
                "Continue only your own attested thread and saved lane work. "
                if resumed
                else "Begin with fresh independent source. "
            )
            + "Your assigned economic question: "
            + RESEARCH_SCOPES[self.team]
            + " Your assigned strategy family is '"
            + family
            + "'. Every configuration you simulate or evaluate MUST declare \"family\": \""
            + family
            + "\" and implement that mechanism; a submission declaring another family is refused."
        )

    def _credit(self, team, clock, segment):
        try:
            return _synchronize_clock_credit(
                self.service.ledger,
                team,
                clock,
                segment,
                policy=self.policy,
                seconds=self.budget_seconds,
            )
        except ValueError:
            # Credit sync cannot proceed when the provider call fails immediately
            # (no research time elapsed to credit).  This is expected when the
            # model endpoint returns an error before any inference completes.
            return None

    def _admitted(self, team, handle, clock, now):
        path = (
            self.service.organizer.root
            / "provider-admissions"
            / team
            / (str(self.service.number) + ".json")
        )
        if path.exists():
            return
        with handle.relay._lock:
            provider = handle.relay.provider_admission
        if (
            not provider
            or provider.get("transport_classification") != "actual_provider_transport"
            or provider.get("thread_id") != handle.rpc.thread_id
            or handle.poll() is not None
            or provider.get("at", now + 1) > now
            or clock.remaining(now) <= 0
        ):
            return
        with self.service.ledger.transaction() as db:
            request = db.execute(
                "SELECT id FROM requests WHERE id=? AND team=? AND round=?",
                (provider["request_id"], team, self.service.number),
            ).fetchone()
        if request is None:
            raise ValueError("actual provider admission lacks its original resource reservation")
        prepared, _ = _read(
            self.service.organizer.root, f"admissions/{team}/{self.service.number}.json"
        )
        requested, _ = _read(
            self.service.organizer.root, f"admissions/{team}/{self.service.number}-request.json"
        )
        body = dict(
            schema="top40-v64-provider-admission-v1",
            binding=self.service.organizer.context,
            team=team,
            round=self.service.number,
            session=handle.rpc.thread_id,
            provider=provider,
            first_request_observed_at=requested["first_request_observed_at"],
            exact_user_request_at=None,
            readiness_admitted_at=prepared["admitted_at"],
            provider_admitted_at=provider["at"],
            clock_remaining_seconds=clock.remaining(now),
            original_clock_preserved=True,
        )
        _write_once(
            self.service.organizer.root, str(path.relative_to(self.service.organizer.root)), body
        )
        print(json.dumps(body, allow_nan=False), flush=True)

    def _last_main(self, team):
        """Retain completed development evidence at the natural deadline, without another turn."""
        from .sealed import _selection_score

        if (self.service.root / "stops" / (team + ".json")).exists():
            return None
        organizer = self.service.organizer
        with organizer.ledger.transaction() as db:
            rows = db.execute(
                "SELECT identity FROM assessments WHERE team=? AND round=? ORDER BY identity",
                (team, self.service.number),
            ).fetchall()
        qualified = []
        for row in rows:
            identity = row["identity"]
            assessment, actual = _read(
                organizer.root, f"assessments/{team}/{self.service.number}/{identity}.json"
            )
            if actual != organizer.ledger.assessment_identity(team, self.service.number, identity):
                raise ValueError("a deadline checkpoint changed after organizer publication")
            if not assessment["eligible_for_outer"]:
                continue
            main = self._main(team, identity)
            numerical = verify_report(
                organizer.numerical_report_path(team, identity),
                binding=main["assessment"]["binding"],
            )
            if numerical["phase"] != "development" or numerical["numerical_status"] != "passed":
                raise ValueError("deadline retention requires complete development-only evidence")
            lower, drawdown = _selection_score(numerical)
            qualified.append(dict(identity=identity, sharpe_lower_bound=lower, drawdown=drawdown))
        if not qualified:
            return None
        # V64 wall geography: within one round's deadline, retention is the deterministic
        # non-performance rule — lowest candidate identity (a content digest). Sharpe is
        # recorded as organizer-side evidence but carries no selection authority.
        selected = min(qualified, key=lambda row: row["identity"])
        relative = f"deadline-selections/{team}/{self.service.number}.json"
        selection = dict(
            schema="top40-v64-natural-deadline-selection-v1",
            binding=organizer.context,
            team=team,
            round=self.service.number,
            criterion="process_pass_last_round_then_lowest_identity_sharpe_reported_only",
            qualified=qualified,
            selected=selected["identity"],
            adaptive_research_extended=False,
            reserved_performance_opened=False,
        )
        if (organizer.root / relative).exists():
            if _read(organizer.root, relative)[0] != selection:
                raise ValueError("the original deadline selection cannot be replaced")
        else:
            _write_once(organizer.root, relative, selection)
        return dict(identity=selected["identity"])

    def _freeze(self, team, identity):
        return self.service.organizer.freeze(team, self.service.number, identity)

    def _main(self, team, identity):
        organizer = self.service.organizer
        report, actual = _read(
            organizer.root, f"assessments/{team}/{self.service.number}/{identity}.json"
        )
        if (
            actual != organizer.ledger.assessment_identity(team, self.service.number, identity)
            or not report["eligible_for_outer"]
        ):
            raise ValueError("a complete immutable V14 assessment is required")
        organizer._verify_assessment(report)
        report_path = organizer.numerical_report_path(team, identity)
        path = report_path.parent
        binding = report["binding"]
        numerical = verify_report(report_path, binding=binding)
        bundle, _ = _read(path / "bundles", numerical["bundle"] + ".json")
        return dict(
            configuration=bundle["configuration"],
            source_sha256=binding["source"],
            assessment=report,
        )

    def _frozen_close(self, team, handle, receipt):
        stopped = self.service.root / "stops" / (team + ".json")
        if stopped.exists() and type(handle) is runtime.SessionHandle:
            held = self.service.ledger.status(team)
            with handle.relay._lock:
                refusal = handle.relay._last_admission_refusal
                failed = bool(handle.relay._failed_requests)
            if (
                handle.poll() is not None
                and not handle.kill_failed
                and receipt.init_ok
                and not receipt.denials
                and not receipt.init_failures
                and not runtime.streams.model_violations(receipt, self.policy)
                and not held["running"]
                and not held["tokens_reserved_active"]
                and not held["inference_overrun"]
                and not failed
                and isinstance(refusal, dict)
                and refusal.get("reason") == "research_closed"
                and refusal.get("transport_classification") == "actual_provider_transport"
                and refusal.get("scope")
                == dict(
                    thread_id=handle.rpc.thread_id, turn_id=handle.rpc.turn_id, compaction=False
                )
            ):
                stop, _ = _read(self.service.root, "stops/" + team + ".json")
                return dict(
                    reason="verified_voluntary_stop", stop=digest(stop), refusal=digest(refusal)
                )
        return _verified_frozen_local_close(
            self.service, team, handle, receipt, policy=self.policy, load_main=self._main
        )

    def run_team(self, spec, *, resource_epoch=None):
        from .recovery import validate_host_grant

        if resource_epoch is not None:
            raise ValueError("V14 operational recovery requires its canonical original host grant")
        self.team = spec.team
        state_path = self.service.root / "sessions" / (spec.team + ".json")
        previous = _read(state_path.parent, state_path.name)[0] if state_path.exists() else {}
        self.maximum_attempts = 6 + validate_host_grant(
            self.service.organizer, spec.team, self.service.number, previous
        )
        # The ledger's _row() creates a rounds row with running set to now, which would
        # cause run_team() to bail with "recovery_required" before ever launching the jail.
        # Reset it so the round starts fresh with a full budget — but only while the round is
        # genuinely untouched. Clearing it unconditionally wiped a round that had already done
        # work: round 1 of release a176b7a6 evaluated three candidates, closed, and credited
        # 0 of its 5,400 seconds, because the reset ran again after the tickets existed.
        self.service.ledger.reset_untouched_round(spec.team, self.service.number)
        # Reclaim stale pending inference reservations from a previous failed provider
        # call so usage_reconciliation_required does not block a fresh attempt.
        with self.service.ledger.transaction() as db:
            db.execute(
                "DELETE FROM requests WHERE team = ? AND round = ? AND status != 'settled'",
                (spec.team, self.service.number),
            )
        state = super().run_team(spec)
        # Mandatory round-end measurement: if the researcher left no measured main, the host
        # measures the lane entry so every round produces a measured book. The prompt promises
        # "the host measures whatever is in the lane when the round ends"; this makes it true
        # regardless of researcher behavior or provider flakiness. The outer evaluation re-scores
        # the measured book for eligibility.
        if state["status"] in (
            "no_completed_main",
            "organizer_recovery_required",
            "retry_limit_reached",
        ):
            measured = self._measure_lane_entry(spec)
            if measured is not None:
                state = measured
        # Close the round on every terminal path. Closing only on "no_completed_main" left a round
        # that ended as stopped_no_submission open forever, and every later round was then refused
        # with "earlier rounds must remain present and closed": round 2 of release 8ce01b74 had no
        # begun ticket and no active request, yet rounds 3 could not start.
        if not self.service.organizer.ledger.round_closed(spec.team, self.service.number):
            self._close_round(spec.team)
        if state["status"] == "no_completed_main":
            state["stopping_reason"] = "deadline_without_completed_qualified_candidate"
        state["robustness_clock"] = self._robustness_clock(spec.team, self.service.number)
        atomic_json(self.service.root / "sessions" / (spec.team + ".json"), state)
        return state

    def _robustness_clock(self, team, number):
        # V64 improvement 7: robustness-first clock. A round must spend at least the declared
        # robustness fraction of its measurement work out-of-sample (evaluate replays) rather than
        # fitting development (training simulate replays). Replay counts are the spend proxy the
        # ledger retains; the fraction is recorded so a round that only fit development is visible.
        ledger = self.service.organizer.ledger
        with ledger.transaction() as db:
            robustness_replays = db.execute(
                "SELECT COUNT(*) FROM ticket_replays WHERE team=? AND round=?", (team, number)
            ).fetchone()[0]
        development_replays = len(
            list((self.service.root / "simulations" / team).glob("*.json"))
        ) if (self.service.root / "simulations" / team).exists() else 0
        total = robustness_replays + development_replays
        fraction = (robustness_replays / total) if total else 0.0
        minimum = self.service.organizer.design["generalization"]["clock_split"]["robustness_min_fraction"]
        return dict(
            robustness_replays=robustness_replays,
            development_replays=development_replays,
            robustness_fraction=fraction,
            robustness_min_fraction=minimum,
            robustness_minimum_met=fraction >= minimum,
        )

    def _close_round(self, team):
        """Close the round, terminating work the deadline interrupted.

        ``close_round`` refuses while any ticket is ``begun``, so a replay cut off by the clock
        left the round unclosed and made every later round unreachable. Only a genuine deadline
        may terminate the work, and it is recorded as failed rather than discarded.
        """
        ledger = self.service.organizer.ledger
        try:
            ledger.close_round(team, self.service.number)
            return
        except Exception:
            pass
        # A reservation is a bound, not a charge. A provider call that never returned leaves its
        # reservation pending, and close_round then refuses the round forever: release 525bd42a
        # produced a complete eight-replay assessment and still could not close team-01 round 2.
        # The release is recorded rather than silently dropped, so the amount stays visible.
        released = []
        with ledger.transaction() as db:
            rows = db.execute(
                "SELECT id, reserved FROM requests WHERE team=? AND round=? AND status!='settled'",
                (team, self.service.number),
            ).fetchall()
            for row in rows:
                db.execute("UPDATE requests SET status='settled', used=0 WHERE id=?", (row["id"],))
                released.append(dict(request=row["id"], reserved=row["reserved"]))
        if released:
            atomic_json(
                self.service.root
                / "close-releases"
                / (team + "-" + str(self.service.number) + ".json"),
                dict(
                    schema="top40-v64-close-release-v1",
                    team=team,
                    round=self.service.number,
                    released=released,
                    interpretation=(
                        "A provider call that never returned left its reservation pending. No usage "
                        "was recorded, so the bound was released instead of charged to the team; the "
                        "reserved amount remains visible here."
                    ),
                ),
            )
        # The round is over whether the clock expired or the participant's turn ended: an in-flight
        # replay still blocks close_round, and refusing to terminate it strands the edition.
        ledger.terminate_round_at_deadline(team, self.service.number, force=True)
        ledger.close_round(team, self.service.number)

    def _measure_lane_entry(self, spec):
        """Measure the lane entry at round end when the researcher left no measured main.

        Records a training-window host replay of the exact lane bytes as the round's measured
        book and writes the feedback the prompt promises into the lane. Returns a finished state,
        or None when the lane holds no measurable entry (or the replay fails), leaving the
        original no_completed_main outcome intact.
        """
        team = spec.team
        lane = Path(spec.stage) / "lane"
        strategy = lane / "strategy.py"
        config_path = lane / "configuration.json"
        if not strategy.is_file() or not config_path.is_file():
            return None
        organizer = self.service.organizer
        try:
            configuration = json.loads(config_path.read_text())
            bundle = organizer._snapshot(strategy, configuration)
            result = organizer.simulate(
                team,
                self.service.number,
                bundle["source"],
                bundle["configuration"],
                mandatory=True,
            )
        except Exception as error:
            atomic_json(
                self.service.root / "incidents" / (team + "-lane-measure.json"),
                dict(
                    team=team,
                    round=self.service.number,
                    error_type=type(error).__name__,
                    code_message=str(error)[:1000],
                ),
            )
            return None
        sim_key = organizer._simulation_key(bundle)
        with organizer.ledger.transaction() as db:
            db.execute(
                "UPDATE rounds SET main=? WHERE team=? AND number=?",
                (sim_key, team, self.service.number),
            )
        training = result.get("training", {})
        feedback = dict(
            schema="top40-v64-round-end-measurement-v1",
            team=team,
            round=self.service.number,
            identity=sim_key,
            evidence_scope="training_only",
            measurement=result,
        )
        (lane / "feedback.json").write_text(
            json.dumps(feedback, indent=2, allow_nan=False) + "\n"
        )
        (lane / "feedback.md").write_text(
            "# Round-end host measurement (training window)\n\n"
            f"- net_sharpe: {training.get('net_sharpe')}\n"
            f"- net_return: {training.get('net_return')}\n"
            f"- maximum_hourly_drawdown: {training.get('maximum_hourly_drawdown')}\n\n"
            "The host measured the lane entry at round end. This is a training-window replay; "
            "the outer evaluation re-scores it for eligibility.\n"
        )
        return dict(
            team=team,
            role="researcher",
            sessions={},
            resumed=[],
            attempts=0,
            status="finished",
            main=sim_key,
            stopping_reason="host_round_end_measurement",
            checks=dict(
                eligible_for_outer=False,
                statistical_eligibility=False,
                launch_authority=False,
            ),
            measurement=result,
        )

    def _frozen_checks(self, team, held, state, state_path):
        if held["main"] is None:
            stopped, _ = _read(self.service.root, "stops/" + team + ".json")
            state.update(status="stopped_no_submission", stopping_reason=stopped["reason"])
        else:
            main = self._main(team, held["main"])
            state.update(
                status="finished",
                checks=dict(
                    eligible_for_outer=True,
                    assessment=digest(main["assessment"]),
                    statistical_eligibility=False,
                    launch_authority=False,
                ),
            )
        self._close_round(team)
        atomic_json(state_path, state)
        return state

    def run(self, specs, *, decision):
        require_runtime()
        if type(decision) is not Activation or decision != self.activation or not specs:
            raise PermissionError("an explicit qualified V14 activation is required")
        results = {}
        for team, spec in specs.items():
            if team != spec.team:
                raise ValueError("team stage identities differ")
            decision.verify(self.service, spec)
            self.service.organizer.admit(
                team, self.service.number, authorization=decision.authorization, start_clock=False
            )
            results[team] = self.run_team(spec)
            retry = 0
            while results[team]["status"] == "usage_reconciliation_required" and retry < self.maximum_attempts:
                results[team] = self.run_team(spec)
                retry += 1
            if results[team]["status"] not in TERMINAL:
                break
        return results


def qualify_provider(release, *, team, authorization):
    from .native_qualification import qualify_provider as execute

    return execute(release, team=team, authorization=authorization)


def _specification(value):
    fields = dict(value)
    fields["stage"], fields["stage_root"] = Path(fields["stage"]), Path(fields["stage_root"])
    fields["cpus"] = tuple(fields["cpus"])
    fields["binds"] = tuple(
        runtime.jail.Bind(**(item | dict(source=Path(item["source"])))) for item in fields["binds"]
    )
    return runtime.jail.JailSpec(**fields)


def run_research(release_path, authorization, *, team=None, number=1, all_rounds=False):
    """Run only the currently authorized and qualified selected teams, one at a time."""
    require_runtime()
    from crypto_trade.tournament.v9.snapshot import build_is_mount

    from .export import verify_kit
    from .release import _authority, artifact, load_release, require_admission
    from .service import OrganizerService
    from .workspace import prepare_stage, verify_stage

    release_path, authorization = Path(release_path), Path(authorization)
    release = load_release(release_path)
    request = _authority(authorization, release, "start_v14_research")
    teams = (
        (team,)
        if team
        else tuple(
            item["team"]
            for item in release.design["roster"]["assignments"]
            if item["team"] in request.get("teams", [])
        )
    )
    if not teams or len(set(teams)) != len(teams):
        raise ValueError("select an explicit nonempty authorized V14 team scope")
    if type(number) is not int or not 1 <= number <= release.design["research_budget"]["rounds"]:
        raise ValueError("unknown authorized V14 research round")
    for selected in teams:
        require_admission(release_path, authorization, team=selected, binding=release.binding)
    if all_rounds:
        completed = {}
        for selected in teams:
            completed[selected] = {}
            for current in range(number, release.design["research_budget"]["rounds"] + 1):
                result = run_research(release_path, authorization, team=selected, number=current)
                completed[selected][str(current)] = result[selected]
                if result[selected]["status"] not in TERMINAL:
                    return dict(
                        status="recovery_required", teams=completed, original_limits_preserved=True
                    )
        return dict(
            status="research_rounds_complete", teams=completed, field_independence_certified=False
        )
    stage_root = Path.home() / ".top40v64-stage"
    pin = artifact(release.artifacts["toolchain"], synthetic=False)
    if pin != stage_root / "toolchain.json":
        raise ValueError("research requires the exact V14-owned native toolchain")
    record = json.loads(pin.read_text())
    kit_source = artifact(release.artifacts["kit"], synthetic=False).parent
    kit_identity = verify_kit(kit_source, design=release.design)
    kit = stage_root / "kits" / kit_identity
    if not kit.exists():
        shutil.copytree(kit_source, kit, copy_function=shutil.copyfile)
    if verify_kit(kit, design=release.design) != kit_identity:
        raise ValueError("the native kit differs from the reviewed V14 export")
    training_root = stage_root / "training"
    training_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    identity = build_is_mount(
        release.store.root,
        training_root,
        cut=pd.Timestamp(release.design["calendar"]["training"]["end"]),
    )
    training = training_root / ("is-" + identity)

    # Create worker from design execution config
    sr = release.design["execution"]["strategy_runtime"]
    worker_config = dict(
        lookback_hours=sr.get("max_lookback_hours", 24),
        max_positions=sr.get("max_lookback_hours", 5),
        cpu_seconds_per_decision=sr.get("cpu_seconds_per_decision", 120),
        wall_seconds_per_decision=sr.get("wall_seconds_per_decision", 600),
        max_memory_mb=sr.get("max_memory_mb", 8192),
        max_lookback_days=sr.get("max_lookback_days", 730),
        max_rows_per_request=sr.get("max_rows_per_request", 2000000),
        memory_margin_mb=sr.get("memory_margin_mb", 64),
    )
    # Compute identity from config WITHOUT the __identity__ key
    worker_config["__identity__"] = hashlib.sha256(json.dumps({k: v for k, v in worker_config.items() if k != "__identity__"}, sort_keys=True).encode()).hexdigest()
    # Use the reviewed release worker. Building an ad-hoc worker here (a different interpreter
    # path) changed implementation_identity relative to release.worker, so every organizer
    # command that reopens this round -- recover, paper, sealed -- computed a different ledger
    # binding and could not open it.
    worker = dataclasses.replace(release.worker, configuration=worker_config)

    organizer = OrganizerService(
        design=release.design,
        store=release.store,
        worker=worker,
        root=release.root,
        classification="actual_executed",
        policy=release.policy,
        release=release_path,
    )
    service = RoundService(organizer, number)
    map_path = release.root / "native-stages" / (str(number) + ".json")
    mapping = (
        json.loads(map_path.read_text())
        if map_path.exists()
        else dict(
            schema="top40-v64-native-stage-map-v1",
            release=release.identity,
            round=number,
            stages={},
        )
    )
    if mapping["release"] != release.identity or mapping["round"] != number:
        raise ValueError("the original native stage map belongs to another release or round")
    result = {}
    for selected in teams:
        if selected in mapping["stages"]:
            spec = _specification(mapping["stages"][selected])
            verify_stage(spec, design=release.design, number=number)
        else:
            spec = prepare_stage(
                selected,
                design=release.design,
                stage_root=stage_root,
                kit=kit,
                training=training,
                number=number,
            )
            if number > 1:
                prior_map = json.loads(
                    (release.root / "native-stages" / (str(number - 1) + ".json")).read_text()
                )
                previous = _specification(prior_map["stages"][selected])
                verify_stage(previous, design=release.design, number=number - 1)
                if previous.team != selected:
                    raise ValueError("previous-round work belongs to another participant")
                shutil.copytree(
                    previous.stage / "lane",
                    spec.stage / "lane/previous-round",
                    symlinks=True,
                    ignore=shutil.ignore_patterns(".t14-host"),
                )
            mapping["stages"][selected] = json.loads(
                json.dumps(dataclasses.asdict(spec), default=str)
            )
            atomic_json(map_path, mapping)
        policy = engine_policy(release.design, team=selected)
        activation = Activation(release_path, authorization, policy, number)
        coordinator = ResearchCoordinator(
            service,
            activation=activation,
            toolchain=pin,
            cli=Path(record["cli"]["path"]),
            venv=stage_root / "venv",
            evidence_root=release.root / "qualified",
        )
        result.update(coordinator.run({selected: spec}, decision=activation))
        if result[selected]["status"] not in TERMINAL:
            break
    return result