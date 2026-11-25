"""The user's decision and the packet it is made from (spec §9; plan Task 31). Organizer-only.

**The user decides the final stage.** The pre-registered result -- the ranking and the finalist
walk journaled as ``is_ranked`` -- stays the audit record; the user sees everything and decides,
and the decision is journaled as ``user_decision`` with the user's own words **verbatim**
(:func:`record_decision`): the quote is stored exactly as given, never trimmed, normalised or
paraphrased, beside the organizer's structured reading of it. A decision without a quote is
refused here, before the journal (which refuses it too) is touched.

**The packet** (:func:`decision_packet`, checkpoint C2) shows every team of the round -- the
unscored ones and those whose organizer faults were repaired too -- not only the finalists:
each one's tier and reason, every ranked key, every positive Sharpe (the standing rule: the user
sees every positive Sharpe and decides), the fold Sharpes, the BTC regime cells, the bootstrap
Sharpe CI, the DSR with its inputs, the drawdowns, the stop statistics, the near-duplicate pairs,
the correlations among the finalists, the ledger disclosures and the witness's findings, the
teams flagged ``reference_clone`` (R-REFERENCE-CLONE: a near-duplicate of a reference book or a
probe, never a finalist), and the reference and BTC rows beside them. Each team row has
a ``divergence`` slot: the IS-versus-holdout divergence flag belongs to the holdout packet
(Task 32), which fills it; the IS packet leaves it ``null``.

**The vocabulary** (Task 33 fix round 1; the orchestrator skill's decision table, read by
``scripts/top40v8_status.py``). The ``decision`` mappings of the tournament's checkpoints and stops;
:func:`record_decision` refuses one of these actions in another shape (:func:`decision_problems`):

- ``{"action": "activate"}`` -- C1, the green light (``activation_check.ACTIVATE_ACTION``); it may
  name the rehearsal it was given on (``"rehearsal_completed": <record sha256>``);
- ``{"action": "hold"}`` / ``{"action": "resume"}`` -- the user's global stop: launch nothing new,
  anywhere, until a later ``resume`` (before A1, a later green light lifts it too). Before A1 a
  hold -- or any later action but a ``resume`` -- also withdraws the green light: A1 refuses until
  a new ``activate`` (``activation_check.green_light_problem``). No ``round_id``: an open round is
  paused with ``top40v8_round.py pause``, which its runner honours;
- ``{"action": "cancel", "scope": "tournament" | <round id>}`` -- after the explicit word and a
  confirmation; it archives, never deletes. A round's cancel takes effect at once, even before the
  round opens (the status never proposes opening it);
- ``{"action": "proceed", "round_id": <R>}`` and ``{"action": "extend_rounds", "round_id": <R>,
  "rounds": <n>}`` -- C2 (``n`` a positive integer; the user's latest answer for a round wins);
- ``{"action": "freeze"}`` -- C3 (``freeze.FREEZE_ACTION``);
- ``{"desks": {"desk-1": <team>, ...}}`` -- C4 (``catchup`` reads it);
- ``{"action": "launch", "launch": "YYYY-MM-DD"}`` -- C5, the launch Monday;
- ``{"action": "amend", "reason": <text>}`` -- the user's approval of an amendment of A1 after a
  code, kit or policy fix (ruling R-A1-AMENDMENT, ``activation_check.AMEND_ACTION``), before
  ``top40v8_activate.py amend``; the reason is non-empty text.

Other actions are journaled as given. :func:`verbatim_words` reads the user's words for every CLI
that journals them (ruling R-QUOTE-VERBATIM): from a file or standard input, byte for byte, never
through a shell's double quotes.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO

from crypto_trade.tournament.v8 import evaluate
from crypto_trade.tournament.v8 import journal as journal_module
from crypto_trade.tournament.v8.official import OfficialResult
from crypto_trade.tournament.v8.policy import POLICY, Policy
from crypto_trade.tournament.v8.publish import sharpe_ci
from crypto_trade.tournament.v8.scoring import Score
from crypto_trade.tournament.v8.simulation import strict_json

PACKET_SCHEMA = "top40-v8-decision-packet-v1"
DIVERGENCE = "divergence"

# The decision vocabulary (see the module docstring).
ACTIVATE = "activate"
HOLD = "hold"
RESUME = "resume"
CANCEL = "cancel"
PROCEED = "proceed"
EXTEND = "extend_rounds"
FREEZE = "freeze"
LAUNCH = "launch"
# R-A1-AMENDMENT (gap G6): the user's approval of an amendment of A1; in ACTIONS since the skill's
# decision table names it (Task 33 fix round 2).
AMEND = "amend"
DESKS = "desks"
TOURNAMENT = "tournament"  # the scope of a cancel of everything
ACTIONS = (ACTIVATE, HOLD, RESUME, CANCEL, PROCEED, EXTEND, FREEZE, LAUNCH, AMEND)
_ROUND = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class DecisionError(ValueError):
    """A decision that cannot be recorded as given: no verbatim quote, or no decision."""


def record_decision(
    journal: Path, *, quote: str, decision: Mapping[str, object]
) -> journal_module.Record:
    """Journal the user's decision: ``quote``, the user's words exactly as given, and
    ``decision``, the organizer's structured reading of them. A missing, empty or whitespace
    quote, or an empty decision, is refused (``DecisionError``)."""

    if not isinstance(quote, str) or not quote.strip():
        raise DecisionError(
            "a user decision needs the user's own words, verbatim, as a non-empty quote; the "
            "organizer never records a paraphrase"
        )
    if not isinstance(decision, Mapping) or not decision:
        raise DecisionError("a user decision needs what was decided, as a non-empty mapping")
    problems = decision_problems(decision)
    if problems:
        raise DecisionError("; ".join(problems))
    return journal_module.append(
        journal, journal_module.USER_DECISION, {"quote": quote, "decision": dict(decision)}
    )


def _is_round(value: object) -> bool:
    return isinstance(value, str) and bool(_ROUND.fullmatch(value))


def decision_problems(decision: Mapping[str, object]) -> list[str]:
    """Why ``decision`` is not a shape of the vocabulary its action (or ``desks``) names; empty
    when it is, or when it names no action of the vocabulary."""

    action = decision.get("action")
    problems = []
    if action in (HOLD, RESUME) and "round_id" in decision:
        problems.append(
            f"a {action} is global and names no round: an open round is paused with "
            "top40v8_round.py pause, which its runner honours"
        )
    elif action == CANCEL:
        scope = decision.get("scope")
        if scope != TOURNAMENT and not _is_round(scope):
            problems.append(f'a cancel names its scope: "{TOURNAMENT}" or a round id')
    elif action in (PROCEED, EXTEND):
        if not _is_round(decision.get("round_id")):
            problems.append(f"a {action} names the round it answers (round_id)")
        rounds = decision.get("rounds")
        if action == EXTEND and (
            isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1
        ):
            problems.append("an extend_rounds names how many rounds, as a positive integer")
    elif action == LAUNCH:
        launch = decision.get("launch")
        try:
            day = dt.date.fromisoformat(str(launch)) if isinstance(launch, str) else None
        except ValueError:
            day = None
        if day is None or day.isoformat() != launch or day.weekday() != 0:
            problems.append('a launch names its Monday as "YYYY-MM-DD"')
    elif action == AMEND:
        reason = decision.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            problems.append("an amend names the fix it approves, as a non-empty 'reason'")
    if DESKS in decision:
        desks = decision[DESKS]
        if (
            not isinstance(desks, Mapping)
            or not desks
            or not all(isinstance(k, str) and isinstance(v, str) and v for k, v in desks.items())
        ):
            problems.append("desks map each desk to its team")
    return problems


def verbatim_words(
    text: str | None,
    path: str | Path | None = None,
    stdin: bool = False,
    *,
    stream: BinaryIO | None = None,
) -> str | None:
    """The words exactly as given (ruling R-QUOTE-VERBATIM): the argument, else a file, else
    standard input -- the bytes decoded as UTF-8, strictly, nothing stripped, normalised or added.
    ``None`` when none was given. Bytes that are not UTF-8, or a file that cannot be read, are
    refused (``DecisionError``)."""

    try:
        if path is not None:
            data = Path(path).read_bytes()
        elif stdin:
            data = (stream if stream is not None else sys.stdin.buffer).read()
        else:
            return text
    except OSError as error:
        raise DecisionError(f"the words cannot be read: {error}") from None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DecisionError(f"the words are not UTF-8: {error}") from None


def decision_packet(
    round_id: str,
    *,
    ranked: Sequence[Score],
    finalists: Sequence[Score],
    results: Mapping[str, OfficialResult],
    pairs: Sequence[Mapping[str, Any]],
    references: Sequence[Mapping[str, Any]],
    final: bool,
    stage: str = "is",
    ledgers: Mapping[str, Mapping[str, Any]] | None = None,
    witness_findings: Sequence[Mapping[str, Any]] = (),
    unscored: Mapping[str, str] | None = None,
    faults: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    evaluations: Mapping[str, Mapping[str, Any]] | None = None,
    rulings: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    violations: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    organizer_findings: Sequence[Mapping[str, Any]] = (),
    reference_clones: Mapping[str, Sequence[str]] | None = None,
    reference_pairs: Sequence[Mapping[str, Any]] = (),
    policy: Policy = POLICY,
) -> dict[str, object]:
    """The C2 packet of ``round_id`` (see the module docstring), strict JSON:

    - every ranked team with its numbers, pinned to the evaluation it was ranked on
      (``evaluations``: its scorecard's sha256, as ``is_ranked`` recorded it), its ledger
      disclosure (``ledgers``) and its critic record: the confirmations in force and those
      rescinded (``rulings``, ``critic.critic_rulings``) and the violations nobody confirmed
      (``violations``);
    - every other team of the round: ``unscored`` (with why) and the organizer ``faults``
      repaired before the ranking (review M5);
    - the positive Sharpes, the finalists and their correlations, the near-duplicate pairs, the
      reference rows, the organizer-attributed critic findings and the witness's findings of the
      round (``witness_findings``);
    - every team flagged ``reference_clone`` -- its books near-duplicate a reference book or a
      degenerate probe, named (``reference_clones``, as ``is_ranked`` journaled them; ruling
      R-REFERENCE-CLONE: never a finalist) -- on its row and together, with every team-reference
      pair (``reference_pairs``)."""

    ledgers = dict(ledgers or {})
    evaluations = dict(evaluations or {})
    rulings = dict(rulings or {})
    violations = dict(violations or {})
    clones = {str(team): sorted(names) for team, names in (reference_clones or {}).items()}

    chosen = [item.team for item in finalists]
    flagged = [pair for pair in pairs if pair.get("near_duplicate")]
    teams = []
    for position, item in enumerate(ranked, start=1):
        result = results[item.team]
        s1, s2 = result.summary_1x, result.summary_2x
        teams.append(
            {
                "position": position,
                "team": item.team,
                "finalist": item.team in chosen,
                "tier": item.tier,
                "reason": item.reason,
                "candidate_sha": item.candidate_sha,
                "sharpe_2x": item.sharpe_rank,
                "worst_fold_2x": item.worst_fold_rank,
                "max_dd_2x": item.max_dd_rank,
                "positive_folds": item.positive_folds,
                "sharpe_1x": item.sharpe_1x,
                "cagr_1x": item.cagr_1x,
                "max_dd_1x": s1.get("max_dd"),
                "fold_sharpes_1x": s1.get("fold_sharpes"),
                "fold_sharpes_2x": s2.get("fold_sharpes"),
                "regime_cells": s1.get("regime_cells"),
                "sharpe_ci": {
                    "level": policy.scoring.bootstrap_ci,
                    "1x": sharpe_ci(
                        evaluate.daily_returns(result, policy.scoring.fold_cost_multiplier),
                        policy=policy,
                    ),
                    "2x": sharpe_ci(
                        evaluate.daily_returns(result, policy.scoring.rank_cost_multiplier),
                        policy=policy,
                    ),
                },
                "dsr": s1.get("dsr"),
                "stops": s1.get("stops"),
                "near_duplicates": sorted(
                    pair["b"] if pair["a"] == item.team else pair["a"]
                    for pair in flagged
                    if item.team in (pair["a"], pair["b"])
                ),
                "reference_clone": clones.get(item.team, []),
                "ledger": ledgers.get(item.team),
                "scorecard_sha256": (evaluations.get(item.team) or {}).get("scorecard_sha256"),
                "critic": {
                    "confirmations": [
                        dict(c) for c in rulings.get(item.team, ()) if not c.get("rescinded_by")
                    ],
                    "rescinded": [
                        dict(c) for c in rulings.get(item.team, ()) if c.get("rescinded_by")
                    ],
                    "unconfirmed_violations": [dict(v) for v in violations.get(item.team, ())],
                },
                DIVERGENCE: None,
            }
        )
    positive = [
        {"team": row["team"], "sharpe_1x": row["sharpe_1x"], "sharpe_2x": row["sharpe_2x"]}
        for row in teams
        if row["sharpe_1x"] > 0.0 or row["sharpe_2x"] > 0.0
    ]
    between = [dict(pair) for pair in pairs if pair["a"] in chosen and pair["b"] in chosen]
    packet = {
        "schema": PACKET_SCHEMA,
        "round_id": round_id,
        "stage": stage,
        "final": bool(final),
        "rule": (
            f"R10: tiers A/B/C; inside a tier the {policy.scoring.rank_cost_multiplier:g}x Sharpe "
            f"({policy.scoring.sharpe_decimals} dp), the worst-fold Sharpe, the max drawdown, the "
            f"candidate hash; top {policy.scoring.finalists} by the near-duplicate walk"
        ),
        "teams": teams,
        "positive_sharpes": positive,
        "finalists": chosen,
        "finalist_correlations": between,
        "near_duplicates": [dict(pair) for pair in flagged],
        "reference_clones": dict(sorted(clones.items())),
        "reference_pairs": [dict(pair) for pair in reference_pairs],
        "references": [dict(row) for row in references],
        "unscored": dict(sorted((unscored or {}).items())),
        "faults": {team: [dict(i) for i in items] for team, items in (faults or {}).items()},
        "demotions": {
            team: [dict(c) for c in items if not c.get("rescinded_by")]
            for team, items in sorted(rulings.items())
            if any(not c.get("rescinded_by") for c in items)
        },
        "rescinds": [
            dict(c) for _, items in sorted(rulings.items()) for c in items if c.get("rescinded_by")
        ],
        "organizer_findings": [dict(item) for item in organizer_findings],
        "witness_findings": [dict(item) for item in witness_findings],
    }
    return strict_json(packet)  # type: ignore[return-value]


def packet_sha256(packet: Mapping[str, object]) -> str:
    """The sha256 of a packet's canonical JSON: what a decision cites as the packet it saw."""

    body = json.dumps(packet, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


__all__ = [
    "ACTIONS",
    "ACTIVATE",
    "AMEND",
    "CANCEL",
    "DESKS",
    "DIVERGENCE",
    "EXTEND",
    "FREEZE",
    "HOLD",
    "LAUNCH",
    "PACKET_SCHEMA",
    "PROCEED",
    "RESUME",
    "TOURNAMENT",
    "DecisionError",
    "decision_packet",
    "decision_problems",
    "packet_sha256",
    "record_decision",
    "verbatim_words",
]
