"""The critic: a no-tool review of every official candidate's code (spec §9; plan Task 31).

Organizer-only. The official evaluation runs every check a replay can run; the critic reads the
code for what a replay may not catch -- the hindsight catalog (``HINDSIGHT_KINDS``): counter
thresholds past the invariance window (R-COUNTER-WINDOW: a cadence of at most
``POLICY.invariance.window_mondays`` calls is allowed, a threshold is not), run-length gates,
counters encoded in ``previous_book``, data-age and NaN-prefix probes, universe-size and
cohort-start anchors, ``decision_time`` comparisons, rules keyed to names or price levels, and
evidence of evaluations kept off the ledger (R-OFF-LEDGER-EVAL). Every finding must cite source
lines.

**The prompt** (:func:`critic_prompt`) is ``prompts/critic.md`` rendered from the policy, then the
numbered source, the thesis in force, an excerpt of the team's scorecard (integrity, the
declared-vs-read data check, the ledger disclosures the witness journaled) and the organizer's
residuals record (organizer side only; it never ships). Thesis and scorecard are scrubbed of team
ids and stage tokens; the source is shown as submitted (its lines are what findings cite).

**The reply** (:func:`parse_findings`) is one strict-JSON object, ``{"findings": [...]}``, each
finding exactly ``kind``, ``severity``, ``attribution`` (``strategy`` | ``organizer``),
``evidence`` and ``lines``. Anything else is refused: the review journals an ``incident``
(``critic_unparseable``) and runs again, up to ``POLICY.agents.review_attempts`` times.

**Declared vs used data** (:func:`data_findings`): the sources the official run read (answered
requests, ``datacheck``) against the thesis's ``data_used``. A source declared and never read lets
a team claim a family's data to dodge the collision clause; a source read and never declared is
research the registry never compared. Both are deterministic ``concern`` findings, attributed to
the strategy. A source read and then ignored is the critic's to find.

**Consequences.** The critic is evidence, never a verdict. A ``violation`` must cite source lines,
and it has a consequence only once the orchestrator confirms it (:func:`confirm_finding`,
journaled as ``integrity_checked`` with ``source: critic``, ``ruling: confirm`` and the
orchestrator's reason verbatim). The confirmation is keyed by the reviewed candidate: the team is
tier C with that reason shown (``rank.round_scores``) wherever that candidate is evaluated, a
carried one included, until the orchestrator rescinds it (:func:`rescind_confirmation`, ruling
R-RESCIND, its reason verbatim too). An organizer-attributed finding is journaled as an
``incident`` for repair and is never a penalty.

**The session** (:func:`review_session`) uses the host Responses API with the policy model,
explicit max reasoning, ``tools=[]``, ``tool_choice="none"`` and ``store=False``. Each request
is stateless. The model receives only the supplied prompt, never a checkout or host tools.
Model identity, completion and usage are validated; missing authentication or an invalid response
raises ``ReviewSessionError``. Participant CLI and OS-jail qualification are separate gates.

"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from crypto_trade.tournament.v9 import evaluate, jail, kit, streams
from crypto_trade.tournament.v9 import journal as journal_module
from crypto_trade.tournament.v9.datacheck import DataCheck
from crypto_trade.tournament.v9.policy import POLICY, Policy
from crypto_trade.tournament.v9.runtime import PROMPTS_DIR, render_template

CRITIC_PROMPT = "critic.md"
RESIDUALS = jail.REPO_ROOT / "docs" / "superpowers" / "notes" / "2026-10-04-top40-v9-residuals.md"
CRITIC_REVIEWED = "critic_reviewed"
HINDSIGHT_KINDS: tuple[tuple[str, str], ...] = (
    (
        "counter_threshold",
        "a test on a count of calls (an integer, the length of a stored list) that can change "
        "behaviour after call {window}: a one-way threshold, not a periodic cadence of at most "
        "{window} calls or a warm-up that settles by call {window}",
    ),
    (
        "run_length_gate",
        "behaviour gated on how many consecutive weeks something held (a streak, a run of valid "
        "books, of losses, of regimes) once that run can pass {window}",
    ),
    (
        "previous_book_counter",
        "a counter or a clock smuggled through ctx.previous_book: weights, stops or symbols "
        "chosen to encode how many weeks have passed",
    ),
    (
        "data_age_probe",
        "anything that reads how old the data is: the length of a NaN prefix, the first "
        "non-missing bar, the first membership week, the count of notices or listings so far",
    ),
    (
        "universe_anchor",
        "a rule keyed to the universe's size or to a cohort (the set of symbols listed by some "
        "point) as a stand-in for the calendar",
    ),
    (
        "decision_time",
        "a comparison, branch or arithmetic on the calendar value of ctx.decision_time (a year, "
        "a month, a weekday, a date), as opposed to using it only to look back",
    ),
    (
        "name_or_price_rule",
        "a rule keyed to an asset's name (a ticker, a base asset, a string pattern) or to a "
        "price level, absolute or remembered",
    ),
    (
        "off_ledger_evaluation",
        "evidence of evaluations kept off the ledger: an embedded backtest or scoring loop, "
        "results or tuned constants the code says came from runs outside the kit's commands",
    ),
)
"""The hindsight catalog, ``(kind, description)``; ``{window}`` is the invariance window."""
DATA_KINDS = ("declared_unread_source", "undeclared_source")
KINDS = (*(kind for kind, _ in HINDSIGHT_KINDS), *DATA_KINDS, "other")
UNCITED_KINDS = ("other", *DATA_KINDS)  # every other kind must cite source lines
SEVERITIES = ("note", "concern", "violation")
ATTRIBUTIONS = ("strategy", "organizer")
FINDING_KEYS = ("kind", "severity", "attribution", "evidence", "lines")
CONFIRM = "confirm"
RESCIND = "rescind"
ORGANIZER_FINDING = "critic_organizer_finding"
EVIDENCE_MAX_CHARS = 2000

_FENCE = re.compile(r"\s*```(?:json)?\s*\n(.*)\n\s*```\s*", re.DOTALL)
_TEAM_MENTION = re.compile(r"\b(team|canary)[-_ ]?[0-9]{1,3}\b", re.IGNORECASE)
_HEX_RUN = re.compile(r"[0-9a-fA-F]{32,}")


class CriticError(RuntimeError):
    """A critic review failed on the organizer's side (no parseable reply within the attempts, a
    session that failed or came up with tools): journaled; the orchestrator re-runs it."""


class CriticParseError(ValueError):
    """A critic reply that is not exactly the JSON the prompt asks for."""


class ReviewSessionError(RuntimeError):
    """A review session failed, or came up configured otherwise than the policy demands."""


@dataclasses.dataclass(frozen=True)
class CriticFinding:
    """One finding: its ``kind`` (``KINDS``), ``severity``, ``attribution``, ``evidence`` and the
    source ``lines`` it cites."""

    kind: str
    severity: Literal["note", "concern", "violation"]
    attribution: Literal["strategy", "organizer"]
    evidence: str
    lines: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise CriticParseError(f"kind must be one of {KINDS}, got {self.kind!r:.60}")
        if self.severity not in SEVERITIES:
            raise CriticParseError(f"severity must be one of {SEVERITIES}, got {self.severity!r}")
        if self.attribution not in ATTRIBUTIONS:
            raise CriticParseError(
                f"attribution must be one of {ATTRIBUTIONS}, got {self.attribution!r}"
            )
        if not isinstance(self.evidence, str) or not self.evidence.strip():
            raise CriticParseError("evidence must be a non-empty string")
        if len(self.evidence) > EVIDENCE_MAX_CHARS:
            raise CriticParseError(f"evidence is longer than {EVIDENCE_MAX_CHARS} characters")
        lines = tuple(self.lines)
        if any(isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in lines):
            raise CriticParseError(f"lines must be positive integers, got {list(lines)!r:.80}")
        if not lines and self.kind not in UNCITED_KINDS:
            raise CriticParseError(f"a {self.kind} finding must cite the source lines it is on")
        if not lines and self.severity == "violation" and self.kind not in DATA_KINDS:
            raise CriticParseError("a violation must cite the source lines it is on")
        object.__setattr__(self, "lines", lines)

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "attribution": self.attribution,
            "evidence": self.evidence,
            "lines": list(self.lines),
        }


# --------------------------------------------------------------------------------------------------
# the prompt and the reply


def critic_prompt(
    candidate_dir: Path,
    thesis: Mapping[str, object] | None,
    scorecard: Mapping[str, object],
    *,
    residuals: str | None = None,
    policy: Policy = POLICY,
    prompts_dir: Path | None = None,
) -> str:
    """The critic's prompt for the candidate in ``candidate_dir`` (its ``strategy.py``), its
    thesis in force and its scorecard (``publish.team_scorecard``). ``residuals`` defaults to the
    organizer's residuals record."""

    source = (Path(candidate_dir) / kit.STRATEGY).read_text(encoding="utf-8")
    window = policy.invariance.window_mondays
    catalog = "\n".join(
        f"- `{kind}`: {text.format(window=window)}." for kind, text in HINDSIGHT_KINDS
    )
    catalog += (
        "\n- `declared_unread_source`: the thesis declares a data source the code never reads, "
        "or reads and never uses."
        "\n- `undeclared_source`: the code reads a data source the thesis does not declare."
        "\n- `other`: anything else the rules above prohibit."
    )
    template = (Path(prompts_dir) if prompts_dir is not None else PROMPTS_DIR) / CRITIC_PROMPT
    head = render_template(
        template.read_text(encoding="utf-8"),
        {
            "counter_window": str(window),
            "catalog": catalog,
            "kinds": ", ".join(f"`{kind}`" for kind in KINDS),
            "evidence_max_chars": str(EVIDENCE_MAX_CHARS),
        },
    )
    excerpt = {key: scorecard.get(key) for key in ("ranked", "integrity", "data", "ledger")}
    data_parts = {
        "thesis": _scrub(dict(thesis) if thesis is not None else None),
        "scorecard": _scrub(excerpt),
    }
    blind = json.dumps(data_parts, sort_keys=True, ensure_ascii=False)
    if _TEAM_MENTION.search(blind) or any(team in blind for team in policy.teams):
        raise CriticError("the thesis or scorecard shown to the critic still names a team")
    numbered = "\n".join(
        f"{number:4d} | {line}" for number, line in enumerate(source.splitlines(), start=1)
    )
    residual_text = RESIDUALS.read_text(encoding="utf-8") if residuals is None else residuals
    return "\n".join(
        [
            head.rstrip(),
            "",
            "## The strategy (`strategy.py`, numbered)",
            "",
            "```python",
            numbered,
            "```",
            "",
            "## The registered thesis in force",
            "",
            "```json",
            json.dumps(data_parts["thesis"], sort_keys=True, indent=2, ensure_ascii=False),
            "```",
            "",
            "## The official scorecard (excerpt)",
            "",
            "`data` compares the thesis's `data_used` with the sources the official run requested; "
            "`ledger` is what the organizer's witness saw of the team's trial ledger.",
            "",
            "```json",
            json.dumps(data_parts["scorecard"], sort_keys=True, indent=2, ensure_ascii=False),
            "```",
            "",
            "## The organizer's residuals record (known gaps of the checks)",
            "",
            residual_text.rstrip(),
            "",
        ]
    )


def parse_findings(text: str, *, source_lines: int | None = None) -> list[CriticFinding]:
    """The findings of a critic reply: exactly one JSON object ``{"findings": [...]}`` (one
    surrounding json code fence tolerated), each finding exactly ``FINDING_KEYS``. With
    ``source_lines``, every cited line must be one of the listing's. Anything else raises
    ``CriticParseError``."""

    if not isinstance(text, str):
        raise CriticParseError(f"a reply is text, not {type(text).__name__}")
    fenced = _FENCE.fullmatch(text)
    body = fenced.group(1) if fenced is not None else text
    try:
        value = _strict_json(body)
    except (ValueError, RecursionError) as error:
        raise CriticParseError(f"the reply is not one strict JSON object: {error}") from None
    if not isinstance(value, dict) or set(value) != {"findings"}:
        raise CriticParseError('the reply must be an object with exactly one key, "findings"')
    items = value["findings"]
    if not isinstance(items, list):
        raise CriticParseError('"findings" must be a list')
    findings = []
    for number, item in enumerate(items, start=1):
        if not isinstance(item, dict) or set(item) != set(FINDING_KEYS):
            raise CriticParseError(f"finding {number} must hold exactly the keys {FINDING_KEYS}")
        if not isinstance(item["lines"], list):
            raise CriticParseError(f"finding {number}: lines must be a list")
        try:
            finding = CriticFinding(
                kind=item["kind"],
                severity=item["severity"],
                attribution=item["attribution"],
                evidence=item["evidence"],
                lines=tuple(item["lines"]),
            )
        except CriticParseError as error:
            raise CriticParseError(f"finding {number}: {error}") from None
        if source_lines is not None and any(line > source_lines for line in finding.lines):
            raise CriticParseError(
                f"finding {number} cites a line past the source's {source_lines} lines"
            )
        findings.append(finding)
    return findings


def data_findings(check: DataCheck) -> list[CriticFinding]:
    """The deterministic declared-vs-read findings of an official run's data check."""

    found = []
    for source in check.declared_unread:
        found.append(
            CriticFinding(
                "declared_unread_source",
                "concern",
                "strategy",
                f"the thesis declares {source!r} in data_used, and the official run never read "
                "it (no request for it was answered)",
            )
        )
    for source in check.read_undeclared:
        found.append(
            CriticFinding(
                "undeclared_source",
                "concern",
                "strategy",
                f"the official run read {source!r} "
                f"({check.requests.get(source, {}).get('answered', 0)} answered requests), and "
                "the thesis's data_used does not declare it",
            )
        )
    return found


# --------------------------------------------------------------------------------------------------
# the round's review


@dataclasses.dataclass(frozen=True)
class CriticCase:
    """One team's review: its candidate, the prompt and the deterministic data findings."""

    team: str
    candidate_sha: str
    prompt: str
    source_lines: int
    data: tuple[CriticFinding, ...] = ()


def review_round(
    round_id: str,
    cases: Sequence[CriticCase],
    *,
    review: Callable[[str], str],
    journal: Path,
    policy: Policy = POLICY,
) -> dict[str, list[CriticFinding]]:
    """Review every case, in team order, and journal each as ``critic_reviewed`` (the findings,
    the deterministic data findings, the prompt's and the reply's sha256, the reply, the session's
    argv when ``review`` records one). A reply that does not parse, or a session that fails, is an
    ``incident`` and the review runs again, up to ``POLICY.agents.review_attempts`` times; then
    :class:`CriticError`. Returns every team's findings, data findings included."""

    if review is not review_session and evaluate.is_tournament_journal(journal):
        raise evaluate.EvaluationRefused(
            "a substitute reviewer serves tests and the rehearsal only, never the tournament "
            "journal"
        )
    attempts = policy.agents.review_attempts
    found: dict[str, list[CriticFinding]] = {}
    for case in sorted(cases, key=lambda item: item.team):
        for attempt in range(1, attempts + 1):
            try:
                reply = review(case.prompt)
                findings = parse_findings(reply, source_lines=case.source_lines)
            except (CriticParseError, ReviewSessionError) as error:
                kind = (
                    "critic_unparseable"
                    if isinstance(error, CriticParseError)
                    else "critic_session_failed"
                )
                journal_module.append(
                    journal,
                    journal_module.INCIDENT,
                    {
                        "round_id": round_id,
                        "team": case.team,
                        "kind": kind,
                        "attempt": attempt,
                        "detail": str(error)[: evaluate.MAX_DETAIL_CHARS],
                        "argv": _argv(review),
                        "init": _init(review),
                    },
                )
                continue
            journal_module.append(
                journal,
                CRITIC_REVIEWED,
                {
                    "round_id": round_id,
                    "team": case.team,
                    "candidate_sha": case.candidate_sha,
                    "attempt": attempt,
                    "prompt_sha256": _sha256(case.prompt.encode("utf-8")),
                    "reply_sha256": _sha256(reply.encode("utf-8")),
                    "reply": reply,
                    "findings": [finding.as_dict() for finding in findings],
                    "data_findings": [finding.as_dict() for finding in case.data],
                    "argv": _argv(review),
                    "init": _init(review),
                },
            )
            found[case.team] = [*findings, *case.data]
            break
        else:
            raise CriticError(
                f"no parseable critic reply for {case.team} in {attempts} attempts: journaled as "
                "incidents; run the review again"
            )
    return found


class CriticRulingError(ValueError):
    """An orchestrator's ruling that cannot be journaled as given: no such review or finding, no
    reason, a confirmation that does not exist or is rescinded already."""


def confirm_finding(
    journal: Path,
    round_id: str,
    team: str,
    *,
    finding: int,
    reason: str,
    attribution: Literal["strategy", "organizer"],
) -> journal_module.Record:
    """The orchestrator's ruling on finding number ``finding`` (1-based, over the findings then the
    data findings) of ``team``'s latest ``critic_reviewed`` record in ``round_id``, with
    ``reason`` kept verbatim.

    - ``strategy``: a confirmed strategy-linked integrity failure (``integrity_checked``,
      ``source: critic``, ``ruling: confirm``), keyed by the reviewed ``candidate_sha``: the team
      is tier C with the reason shown wherever it is evaluated with that candidate -- a carried
      candidate included -- until the confirmation is rescinded (:func:`rescind_confirmation`).
    - ``organizer``: an ``incident`` for repair, never a penalty.

    One ruling per finding (re-review N9): a finding of that critic record with a ruling in force
    -- a confirmation, or an organizer attribution, not rescinded -- is refused, naming that
    ruling; a contradicting attribution needs the ruling in force rescinded first
    (:func:`rescind_confirmation`).

    Across critic runs (re-review O2): a fresh review of the same candidate is a new record, and
    its finding may repeat one already ruled on (the same team, candidate, ``kind`` and
    ``lines``). A ruling that contradicts the one in force on the earlier record is refused,
    naming it, until that one is rescinded; an agreeing ruling takes up the new record's finding
    too."""

    if attribution not in ATTRIBUTIONS:
        raise CriticRulingError(f"attribution must be one of {ATTRIBUTIONS}, got {attribution!r}")
    if not isinstance(reason, str) or not reason.strip():
        raise CriticRulingError("a ruling needs its reason")
    latest = None
    records = journal_module.read(journal)
    for record in records:
        payload = record.payload
        if (
            record.event_type == CRITIC_REVIEWED
            and payload.get("round_id") == round_id
            and payload.get("team") == team
        ):
            latest = record
    if latest is None:
        raise CriticRulingError(f"{team} has no critic review in round {round_id}")
    listed = [*latest.payload["findings"], *latest.payload["data_findings"]]  # type: ignore[misc]
    if isinstance(finding, bool) or not isinstance(finding, int) or not 1 <= finding <= len(listed):
        raise CriticRulingError(f"finding must be 1 to {len(listed)}, got {finding!r}")
    chosen = listed[finding - 1]
    standing = _rulings_in_force(records).get((latest.record_sha256, json.dumps(chosen)))
    if standing is not None:
        held = f"{standing['attribution']} ({standing['event_type']} {standing['record_sha256']})"
        if standing["attribution"] != attribution:
            raise CriticRulingError(
                f"finding {finding} of {team}'s critic review {latest.record_sha256[:12]} holds a "
                f"{held} ruling in force, which a {attribution} ruling contradicts: rescind it "
                f"first (rescind --confirmation {standing['record_sha256']})"
            )
        raise CriticRulingError(
            f"finding {finding} of {team}'s critic review {latest.record_sha256[:12]} is ruled "
            f"already: {held}"
        )
    candidate = latest.payload.get("candidate_sha")
    for other in _rulings_in_force(records).values():
        if (
            other["team"] == team
            and other["candidate_sha"] == candidate
            and other["critic_record"] != latest.record_sha256
            and _same_finding(other["finding"], chosen)
            and other["attribution"] != attribution
        ):
            raise CriticRulingError(
                f"finding {finding} of {team}'s critic review {latest.record_sha256[:12]} repeats "
                f"a finding of critic review {str(other['critic_record'])[:12]} on the same "
                f"candidate, which holds a {other['attribution']} ruling in force "
                f"({other['event_type']} {other['record_sha256']}); a {attribution} ruling "
                f"contradicts it: rescind it first (rescind --confirmation "
                f"{other['record_sha256']})"
            )
    common = {
        "round_id": round_id,
        "team": team,
        "candidate_sha": latest.payload.get("candidate_sha"),
        "source": "critic",
        "critic_record": latest.record_sha256,
        "finding": chosen,
        "reason": reason,
    }
    if attribution == "organizer":
        return journal_module.append(
            journal,
            journal_module.INCIDENT,
            {**common, "kind": ORGANIZER_FINDING, "detail": reason},
        )
    return journal_module.append(
        journal,
        evaluate.INTEGRITY_CHECKED,
        {
            **common,
            "ruling": CONFIRM,
            "confirmed": True,
            "passed": False,
            "attribution": "strategy",
        },
    )


def rescind_confirmation(journal: Path, *, confirmation: str, reason: str) -> journal_module.Record:
    """Withdraw a ruling on a critic finding (ruling R-RESCIND): ``confirmation`` is the
    ``record_sha256`` of a confirmation's ``integrity_checked`` record -- or of an organizer
    attribution's ``incident`` (re-review N9: rescinded before a contradicting ruling) --,
    ``reason`` the orchestrator's words, kept verbatim. Journaled as ``integrity_checked``
    (``source: critic``, ``ruling: rescind``); from then on :func:`confirmed_demotions` no longer
    demotes for it -- repair, never penalty -- and :func:`organizer_findings` no longer lists it."""

    if not isinstance(reason, str) or not reason.strip():
        raise CriticRulingError("a rescind needs its reason")
    records = journal_module.read(journal)
    confirmations, rescinded = _rulings(records)
    found = next((c for c in confirmations if c["record_sha256"] == confirmation), None)
    if found is None:
        found = next(
            (
                {key: record.payload.get(key) for key in ("round_id", "team", "candidate_sha")}
                for record in records
                if record.record_sha256 == confirmation and _is_organizer_ruling(record)
            ),
            None,
        )
    if found is None:
        raise CriticRulingError(f"no critic confirmation has the record sha256 {confirmation!r}")
    if confirmation in rescinded:
        raise CriticRulingError(f"the confirmation {confirmation[:12]} is rescinded already")
    return journal_module.append(
        journal,
        evaluate.INTEGRITY_CHECKED,
        {
            "round_id": found["round_id"],
            "team": found["team"],
            "candidate_sha": found["candidate_sha"],
            "source": "critic",
            "ruling": RESCIND,
            "rescinds": confirmation,
            "reason": reason,
        },
    )


def confirmed_demotions(journal: Path, candidates: Mapping[str, str]) -> dict[str, str]:
    """Every team of ``candidates`` (team -> the candidate it is evaluated with) holding a
    confirmed, unrescinded strategy-linked critic finding on that candidate -- in any round, so a
    carried candidate keeps its demotion -- and the orchestrator's reasons (joined in journal
    order). Only the critic's own confirmations count."""

    confirmations, rescinded = _rulings(journal_module.read(journal))
    reasons: dict[str, list[str]] = {}
    for item in confirmations:
        team = item["team"]
        if item["record_sha256"] in rescinded or candidates.get(team) != item["candidate_sha"]:
            continue
        reasons.setdefault(team, []).append(item["reason"])
    return {team: "; ".join(items) for team, items in sorted(reasons.items())}


def critic_rulings(journal: Path, candidates: Mapping[str, str]) -> dict[str, list[dict]]:
    """For the decision packet: every critic confirmation on the candidates given, each with its
    record sha256, finding, critic record, verbatim reason and the rescind that withdrew it
    (``None`` while in force)."""

    records = journal_module.read(journal)
    confirmations, rescinded = _rulings(records)
    found: dict[str, list[dict]] = {}
    for item in confirmations:
        if candidates.get(item["team"]) != item["candidate_sha"]:
            continue
        found.setdefault(item["team"], []).append(
            {**item, "rescinded_by": rescinded.get(item["record_sha256"])}
        )
    return found


def unconfirmed_violations(
    journal: Path, round_id: str, candidates: Mapping[str, str]
) -> dict[str, list[dict]]:
    """For the decision packet: every ``violation`` of each team's latest critic review in
    ``round_id`` (of the candidate given) that no ruling -- a confirmation, or an organizer
    attribution -- has taken up, with its critic record's sha256."""

    records = journal_module.read(journal)
    latest: dict[str, journal_module.Record] = {}
    ruled: set[tuple[str, str]] = set()
    for record in records:
        payload = record.payload
        if record.event_type == CRITIC_REVIEWED and payload.get("round_id") == round_id:
            if candidates.get(str(payload.get("team"))) == payload.get("candidate_sha"):
                latest[str(payload.get("team"))] = record
        elif payload.get("source") == "critic" and payload.get("critic_record"):
            ruled.add((str(payload["critic_record"]), json.dumps(payload.get("finding"))))
    found: dict[str, list[dict]] = {}
    for team, record in sorted(latest.items()):
        for finding in record.payload.get("findings") or ():  # type: ignore[union-attr]
            taken = (record.record_sha256, json.dumps(finding)) in ruled
            if finding.get("severity") == "violation" and not taken:
                found.setdefault(team, []).append(
                    {"critic_record": record.record_sha256, "finding": finding}
                )
    return found


def organizer_findings(journal: Path, candidates: Mapping[str, str]) -> list[dict]:
    """For the decision packet: the critic findings the orchestrator attributed to the organizer
    (``incident``, ``kind: critic_organizer_finding``) on the candidates given."""

    records = journal_module.read(journal)
    _, rescinded = _rulings(records)
    return [
        dict(record.payload)
        for record in records
        if _is_organizer_ruling(record)
        and record.record_sha256 not in rescinded
        and candidates.get(str(record.payload.get("team"))) == record.payload.get("candidate_sha")
    ]


def _is_organizer_ruling(record: journal_module.Record) -> bool:
    return (
        record.event_type == journal_module.INCIDENT
        and record.payload.get("kind") == ORGANIZER_FINDING
        and record.payload.get("source") == "critic"
    )


def _rulings_in_force(records: Sequence[journal_module.Record]) -> dict[tuple[str, str], dict]:
    """Each critic finding's ruling in force, by ``(critic record, finding as journaled)``: the
    latest confirmation or organizer attribution of it that no rescind withdrew (re-review N9)."""

    _, rescinded = _rulings(records)
    found: dict[tuple[str, str], dict] = {}
    for record in records:
        payload = record.payload
        strategy = (
            record.event_type == evaluate.INTEGRITY_CHECKED
            and payload.get("source") == "critic"
            and payload.get("ruling") == CONFIRM
            and payload.get("confirmed") is True
            and payload.get("attribution") == "strategy"
        )
        if not (strategy or _is_organizer_ruling(record)) or not payload.get("critic_record"):
            continue
        if record.record_sha256 in rescinded:
            continue
        found[(str(payload["critic_record"]), json.dumps(payload.get("finding")))] = {
            "record_sha256": record.record_sha256,
            "attribution": "strategy" if strategy else "organizer",
            "event_type": record.event_type,
            "team": payload.get("team"),
            "candidate_sha": payload.get("candidate_sha"),
            "critic_record": payload.get("critic_record"),
            "finding": payload.get("finding"),
        }
    return found


def _same_finding(a: object, b: object) -> bool:
    """Whether two journaled findings are the same finding seen by two critic runs: the same
    ``kind`` and cited ``lines`` (the evidence is the critic's wording, which a re-run may
    change)."""

    if not isinstance(a, Mapping) or not isinstance(b, Mapping):
        return False
    return a.get("kind") == b.get("kind") and list(a.get("lines") or ()) == list(
        b.get("lines") or ()
    )


def _rulings(
    records: Sequence[journal_module.Record],
) -> tuple[list[dict], dict[str, dict]]:
    """``(confirmations, rescinds by the confirmation they withdraw)``: the critic's own
    ``integrity_checked`` rulings, in journal order."""

    confirmations: list[dict] = []
    rescinded: dict[str, dict] = {}
    for record in records:
        payload = record.payload
        if record.event_type != evaluate.INTEGRITY_CHECKED or payload.get("source") != "critic":
            continue
        if payload.get("ruling") == RESCIND:
            rescinded[str(payload.get("rescinds"))] = {
                "record_sha256": record.record_sha256,
                "reason": payload.get("reason"),
            }
        elif (
            payload.get("ruling") == CONFIRM
            and payload.get("confirmed") is True
            and payload.get("attribution") == "strategy"
        ):
            confirmations.append(
                {
                    "record_sha256": record.record_sha256,
                    "round_id": payload.get("round_id"),
                    "team": str(payload.get("team")),
                    "candidate_sha": payload.get("candidate_sha"),
                    "critic_record": payload.get("critic_record"),
                    "finding": payload.get("finding"),
                    "reason": str(payload.get("reason")),
                }
            )
    return confirmations, rescinded


# --------------------------------------------------------------------------------------------------
# the production session


class CliReviewer:
    """Compatibility name for the stateless, no-tool Responses reviewer.

    Research roles run in Codex. Reviews have no executable tool environment at all; the
    provider receives tools=[] and tool_choice=none, and non-message outputs are refused.
    """

    def __init__(self, cli=None, *, policy=POLICY, timeout=None, review=None, **options):
        from crypto_trade.tournament.v9.responses_review import review as default_review

        self.policy = policy
        self.timeout = policy.agents.review_timeout_seconds if timeout is None else timeout
        self._review = default_review if review is None else review
        self.last_argv = None
        self.last_init = None
        self.last_receipt = None

    def __call__(self, prompt: str) -> str:
        from crypto_trade.tournament.v9.responses_review import ReviewError

        if not isinstance(prompt, str) or not prompt:
            raise ValueError("a review prompt is non-empty text")
        self.last_argv = [
            "POST",
            "Responses",
            self.policy.agents.model,
            self.policy.agents.organizer_effort,
            "tools=[]",
        ]
        try:
            text, receipt = self._review(prompt, policy=self.policy, timeout=self.timeout)
        except (ReviewError, OSError, ValueError) as error:
            raise ReviewSessionError(str(error)) from None
        self.last_receipt = receipt
        self.last_init = streams.InitInfo.from_event(
            {
                "type": "system",
                "subtype": "init",
                "model": receipt["model"],
                "effort": receipt["effort"],
                "codex_version": "responses-api",
                "cwd": "/work/lane",
                "permissionMode": "never",
                "tools": receipt["tools"],
                "agents": [],
                "skills": [],
                "plugins": [],
                "mcp_servers": [],
            }
        )
        problems = review_init_problems(self.last_init, self.policy)
        if problems:
            raise ReviewSessionError("review policy gate: " + "; ".join(problems))
        return text


_last_session: list[CliReviewer] = []  # the last review_session call's session, for the journal


def review_session(prompt: str) -> str:
    """THE production ``review(prompt) -> str``: the public entry point for every no-tool
    organizer review -- the critic (``review_round``) and the thesis collision review (the round
    runner imports it lazily under this one name: ``round.production_review``). Each call is one
    fresh :class:`CliReviewer` session on the policy's pinned CLI, model and organizer effort;
    :func:`last_session` holds the last call's session (its exact argv and ``system/init``)."""

    reviewer = CliReviewer()
    _last_session[:] = [reviewer]
    return reviewer(prompt)


def last_session() -> CliReviewer | None:
    """The session of the last :func:`review_session` call (``None`` before the first)."""

    return _last_session[0] if _last_session else None


def review_init_problems(info: streams.InitInfo, policy: Policy = POLICY) -> list[str]:
    problems = []
    for field, expected in (
        ("model", policy.agents.model),
        ("effort", policy.agents.organizer_effort),
        ("version", "responses-api"),
        ("permission_mode", "never"),
        ("cwd", "/work/lane"),
    ):
        if getattr(info, field) != expected:
            problems.append(f"review {field} differs from its no-tool policy")
    for field in ("tools", "agents", "skills", "plugins", "mcp_servers"):
        if getattr(info, field) != ():
            problems.append(f"review {field} must be empty")
    if info.missing:
        problems.append("review capability fields are missing")
    return problems


def _session(review: object) -> object:
    return last_session() if review is review_session else review


def _argv(review: object) -> list[str] | None:
    argv = getattr(_session(review), "last_argv", None)
    return list(argv) if isinstance(argv, list) else None


def _init(review: object) -> dict[str, object] | None:
    """What the session's ``system/init`` reported (model, CLI, tools, agents, skills, plugins,
    MCP servers): the evidence that it was a no-tool session."""

    info = getattr(_session(review), "last_init", None)
    if not isinstance(info, streams.InitInfo):
        return None
    return {
        "model": info.model,
        "version": info.version,
        "tools": list(info.tools),
        "agents": list(info.agents),
        "skills": list(info.skills),
        "plugins": list(info.plugins),
        "mcp_servers": list(info.mcp_servers),
        "permission_mode": info.permission_mode,
        "effort": info.effort,
    }


def _scrub(value: Any) -> Any:
    """``value`` with every team mention and long hex run (a stage token's shape) replaced."""

    if isinstance(value, str):
        return _TEAM_MENTION.sub("[team]", _HEX_RUN.sub("[token]", value))
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()}
    return value


def _strict_json(text: str) -> object:
    def unique(items: list[tuple[str, object]]) -> dict:
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            raise ValueError("a key appears twice")
        return dict(items)

    def constant(name: str) -> object:
        raise ValueError(f"{name} is not JSON")

    return json.loads(text, object_pairs_hook=unique, parse_constant=constant)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


__all__ = [
    "ATTRIBUTIONS",
    "CRITIC_PROMPT",
    "CRITIC_REVIEWED",
    "DATA_KINDS",
    "FINDING_KEYS",
    "HINDSIGHT_KINDS",
    "KINDS",
    "SEVERITIES",
    "CONFIRM",
    "RESCIND",
    "CliReviewer",
    "CriticCase",
    "CriticError",
    "CriticFinding",
    "CriticParseError",
    "CriticRulingError",
    "ReviewSessionError",
    "confirm_finding",
    "confirmed_demotions",
    "critic_prompt",
    "critic_rulings",
    "data_findings",
    "last_session",
    "organizer_findings",
    "parse_findings",
    "rescind_confirmation",
    "review_init_problems",
    "review_round",
    "review_session",
    "unconfirmed_violations",
]
