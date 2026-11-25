"""The empirical uniqueness check after every round (spec §8.3; plan Task 31). Organizer-only.

The official IS runs of a round are compared pair by pair (``similarity``, Task 15):

- **Exact duplicate:** the same source hash (``candidate_sha``) or the same book-stream hash
  (``stream_sha``).
- **Near-duplicate:** the mean weekly signed-weight cosine S >=
  ``POLICY.similarity.cosine_threshold``, or the residual daily-return correlation rho (net of the
  reference book, at 1x costs) >= ``residual_correlation_threshold`` with S >=
  ``residual_cosine_floor``. The thresholds are the
  policy's (Task 37 re-sets them before A1); the residual reference is
  ``POLICY.similarity.residual_reference``.

**Day labels.** Every run of a round covers the same IS window, so every daily series -- each
team's and the reference's -- must hold exactly the same days. That is checked before anything is
compared: misaligned labels would leave rho undefined for every pair and silently disable the
residual branch of the rule, so they are refused. With aligned days rho is undefined only for a
degenerate series (constant, or explained exactly by the reference: an all-cash stream, say); such
a pair is recorded with ``rho`` null and the cause, and its residual branch cannot fire.

**The references and probes are pair partners too** (ruling R-REFERENCE-CLONE, Task 38). Every
team's official books and 1x daily returns are compared, at the same thresholds, with every
reference book and degenerate probe run in process over the same Mondays
(``rank.reference_rows``' ``books``; :func:`reference_pairs`): the same book stream, or the rule's
near-duplicate, flags the team ``reference_clone``, naming what it matched
(:func:`reference_clones`). Reproducing a reference adds nothing the reference does not already
show, so a flagged team is never a finalist (the walk skips it: ``rank.is_ranking``, and
``sealed.release_body`` on the holdout), and before the final round it gets a diverge directive
too, naming no reference and no number (:func:`diverge_text` with ``reference``). Only a current
result is compared: a team without one (an organizer fault being repaired) is never flagged.

**Afterwards.** The pairs are journaled (``near_duplicate``, every pair with its numbers). Before
the final round the lower-ranked team of each near-duplicate pair gets a "diverge" directive
(:func:`diverge_directives`), issued idempotently for an explicit target round
(:func:`issue_directives`, ``for_round``). Like the thesis directive
(``registry.directive_text``), it names family **labels** only -- the registered primary family of
the higher-ranked partner -- and passes the same guard: each label must be the official taxonomy
label, with no digit, separator or full stop, and :func:`diverge_prompt_block` re-renders a
journaled text and refuses anything that is not exactly what :func:`diverge_text` produces. At
selection the walk skips a team that near-duplicates a finalist already chosen
(``rank.is_ranking`` with :func:`near_dup_lookup`).

**The journal records** (event ``directive_issued``, all ``kind: "diverge"``):

- a directive: ``{"round_id": <the ranked round>, "team": <team id>, "kind": "diverge",
  "for_round": <the research round it targets>, "text": <diverge_text(...)>}``;
- a withdrawal (ruling R-DIVERGE-WITHDRAW), journaled when a later ranking of the same round no
  longer warrants a directive in force, or re-targets the round's directives to another round
  (``retarget``, re-review N8): ``{"round_id", "team", "kind": "diverge", "for_round": <the
  withdrawn directive's>, "withdraws": <directive_digest of the directive's payload>}`` -- no
  ``text``. ``directive_digest`` is the sha256 of the payload's canonical JSON, exactly
  the journal's form: ``json.dumps(payload, sort_keys=True, separators=(",", ":"),
  ensure_ascii=True, allow_nan=False)``, UTF-8.

**In force -- journal order decides.** A directive is in force from its record until a withdrawal
journaled *after* it names its digest; a withdrawal never reaches a directive journaled after it.
A re-ranking that warrants the same directive journals nothing new; one that warrants it again
after its withdrawal journals it anew -- the same payload, so the same digest, and in force again
because it follows the withdrawal (a set of withdrawn digests, read without order, would wrongly
hold it withdrawn). :func:`diverge_in_force` computes exactly this over journal records, and is
what the runner (Task 29b) uses to send only the directives in force and never a withdrawal.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import evaluate, similarity
from crypto_trade.tournament.v9 import journal as journal_module
from crypto_trade.tournament.v9.books import BookStream
from crypto_trade.tournament.v9.official import OfficialResult
from crypto_trade.tournament.v9.policy import POLICY, Policy
from crypto_trade.tournament.v9.publish import LaneArtifactError, write_feedback
from crypto_trade.tournament.v9.references import REFERENCES
from crypto_trade.tournament.v9.scoring import Score
from crypto_trade.tournament.v9.thesis import family_ids
from crypto_trade.tournament.v9.workspace import TeamStage

NEAR_DUPLICATE = "near_duplicate"
REFERENCE_CLONE = "reference_clone"
DIRECTIVE_ISSUED = "directive_issued"
DIVERGE = "diverge"
DIRECTIVE_FILE = "DIRECTIVE-diverge-{round}.json"
DIRECTIVE_SCHEMA = "top40-v9-directive-v1"
UNDEFINED_RHO = "a daily series is constant or explained exactly by the reference"

_DIVERGE = (
    "Diverge before the final round: your official books this round resembled another team's "
    "under the near-duplicate rule, and you rank below it. At selection a team that "
    "near-duplicates a finalist chosen before it is skipped. Change your mechanism or your "
    "signals so your weekly books differ. The family registered by the books yours resembled: "
    "{labels}."
)
_DIVERGE_REFERENCE = (
    "Diverge before the final round: your official books this round resembled one of the "
    "organizer's reference books or degenerate probes (REFERENCES.md) under the near-duplicate "
    "rule. At selection a team whose books near-duplicate a reference or a probe is not eligible "
    "for a finalist slot. Change your mechanism or your signals so your weekly books differ."
)
_ALSO_A_TEAM = (
    " Your books also resembled another team's, which ranks above yours. The family registered "
    "by the books yours resembled: {labels}."
)
_LABELS_TAIL = re.compile(
    r"The family registered by the books yours resembled: (.+?)\.\Z", re.DOTALL
)
_LABEL_SEPARATOR = "; "
_ROUND = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# The thesis directive's guard (registry._LABEL_FORBIDDEN): an official label never holds a digit,
# the label separator or a full stop, so nothing from outside the taxonomy reaches a team.
_LABEL_FORBIDDEN = re.compile(r"[0-9]|; |\.")


class UniquenessError(ValueError):
    """The runs cannot be compared as given (misaligned days, a stranger), or a directive is not
    one this module produces."""


@dataclasses.dataclass(frozen=True)
class Pair:
    """One unordered pair of a round's official runs (``a < b``). ``exact`` is ``"source"`` or
    ``"stream"`` for an exact duplicate; ``near_duplicate`` is the rule's verdict (an exact
    duplicate is one); ``rho_undefined`` says why ``rho`` is ``None``."""

    a: str
    b: str
    cosine: float | None
    rho: float | None
    exact: str | None
    near_duplicate: bool
    rho_undefined: str | None = None
    stop_similarity: float | None = None
    exposure_cosine: float | None = None

    def as_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def pairs(
    results: Mapping[str, OfficialResult],
    reference_daily: pd.Series,
    *,
    sim: similarity.Similarity = POLICY.similarity,
) -> list[Pair]:
    """Every pair of ``results`` (official runs of one window), compared on their published books
    and their 1x daily returns net of ``reference_daily``."""

    names = sorted(results)
    if not isinstance(reference_daily, pd.Series) or not isinstance(
        reference_daily.index, pd.DatetimeIndex
    ):
        raise UniquenessError("the reference's daily returns are a pd.Series indexed by days")
    days = reference_daily.index.as_unit("us")
    reference_daily = pd.Series(reference_daily.to_numpy(dtype=float), index=days)
    fold = POLICY.scoring.fold_cost_multiplier  # the reference's daily returns are at it too
    daily = {name: evaluate.daily_returns(results[name], fold) for name in names}
    for name in names:
        if not daily[name].index.as_unit("us").equals(days):
            raise UniquenessError(
                f"{name}'s daily returns are not on the reference's days: runs of one window must "
                "share every day label, or the residual correlation would be silently undefined"
            )
    candidates = {name: (evaluate.book_stream(results[name]).weeks, daily[name]) for name in names}
    table = similarity.pairwise(candidates, reference_daily, sim=sim)
    found: list[Pair] = []
    for row in table.itertuples(index=False):
        first, second = results[row.a], results[row.b]
        if first.candidate_sha == second.candidate_sha:
            exact = "source"
        elif first.stream_sha == second.stream_sha:
            exact = "stream"
        else:
            exact = None
        found.append(
            Pair(
                a=row.a,
                b=row.b,
                cosine=row.cosine,
                rho=row.rho,
                exact=exact,
                near_duplicate=exact is not None or bool(row.near_duplicate),
                rho_undefined=UNDEFINED_RHO if row.rho is None else None,
                stop_similarity=similarity.stop_similarity(
                    candidates[row.a][0], candidates[row.b][0]
                ),
                exposure_cosine=_exposure_similarity(first, second),
            )
        )
    return found


def _exposure_similarity(a: OfficialResult, b: OfficialResult) -> float | None:
    files = [result.artifacts.get("exposures.parquet") for result in (a, b)]
    if not all(files):
        return None  # synthetic fixtures made before the diagnostic; production always writes it
    frames = [pd.read_parquet(path) for path in files]
    fold = POLICY.scoring.fold_cost_multiplier
    frames = [f[f["cost_multiplier"] == fold] for f in frames]
    return similarity.exposure_cosine(*frames)


def near_duplicates(
    results: Mapping[str, OfficialResult],
    reference_daily: pd.Series,
    *,
    sim: similarity.Similarity = POLICY.similarity,
) -> list[tuple[str, str, float | None, float | None]]:
    """The pairs the rule flags -- exact duplicates included -- as ``(a, b, cosine, rho)``."""

    return [
        (pair.a, pair.b, pair.cosine, pair.rho)
        for pair in pairs(results, reference_daily, sim=sim)
        if pair.near_duplicate
    ]


def near_dup_lookup(found: Sequence[Pair]) -> Callable[[str, str], bool]:
    """``near_dup(team, finalist)`` for ``scoring.select_finalists``: symmetric, and ``False`` for
    every pair not flagged."""

    flagged = {frozenset((pair.a, pair.b)) for pair in found if pair.near_duplicate}

    def near_dup(team: str, other: str) -> bool:
        return frozenset((team, other)) in flagged

    return near_dup


@dataclasses.dataclass(frozen=True)
class ReferencePair:
    """A team's official run against one reference book or degenerate probe (ruling
    R-REFERENCE-CLONE): ``exact`` is ``"stream"`` for the very same book stream;
    ``near_duplicate`` is the rule's verdict at the round's thresholds (an exact duplicate is
    one); ``rho_undefined`` says why ``rho`` is ``None`` (always, against the residual reference
    itself: it explains its own returns exactly)."""

    team: str
    reference: str
    kind: str  # "reference" or "probe"
    cosine: float | None
    rho: float | None
    exact: str | None
    near_duplicate: bool
    rho_undefined: str | None = None
    stop_similarity: float | None = None
    exposure_cosine: float | None = None

    def as_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def reference_pairs(
    results: Mapping[str, OfficialResult],
    partners: Mapping[str, tuple[BookStream, pd.Series]],
    reference_daily: pd.Series,
    *,
    sim: similarity.Similarity = POLICY.similarity,
) -> list[ReferencePair]:
    """Every team of ``results`` against every reference book and degenerate probe of
    ``partners`` (name -> its book stream and 1x daily returns, run in process over the same
    Mondays: ``rank.reference_rows``' ``books``), compared exactly as :func:`pairs` compares two
    teams -- the holdings cosine S over the books, the residual correlation rho of the 1x daily
    returns net of ``reference_daily`` -- and at the same thresholds; the same book stream over
    the stage's weeks (the published books) is an exact duplicate. Every series must hold the
    reference's days (else ``UniquenessError``)."""

    if not isinstance(reference_daily, pd.Series) or not isinstance(
        reference_daily.index, pd.DatetimeIndex
    ):
        raise UniquenessError("the reference's daily returns are a pd.Series indexed by days")
    days = reference_daily.index.as_unit("us")
    reference_daily = pd.Series(reference_daily.to_numpy(dtype=float), index=days)
    fold = POLICY.scoring.fold_cost_multiplier
    teams = {name: evaluate.daily_returns(results[name], fold) for name in sorted(results)}
    for name, series in [*teams.items(), *((n, d) for n, (_, d) in partners.items())]:
        if not series.index.as_unit("us").equals(days):
            raise UniquenessError(
                f"{name}'s daily returns are not on the reference's days: a team and a reference "
                "are compared over the same window"
            )
    found = []
    for team in sorted(results):
        # the published stage weeks: a sealed pass's stream_sha also covers its weeks before the
        # stage (the secret start), which a reference run over the stage never has
        published = evaluate.book_stream(results[team])
        for name, (stream, daily) in sorted(partners.items()):
            cos = similarity.holdings_cosine(published.weeks, stream.weeks)
            rho = similarity.residual_correlation(teams[team], daily, reference_daily)
            exact = "stream" if published.sha256() == stream.sha256() else None
            found.append(
                ReferencePair(
                    team=team,
                    reference=name,
                    kind="reference" if name in REFERENCES else "probe",
                    cosine=cos,
                    rho=rho,
                    exact=exact,
                    near_duplicate=exact is not None or similarity.near_duplicate(cos, rho, sim),
                    rho_undefined=UNDEFINED_RHO if rho is None else None,
                )
            )
    return found


def reference_clones(found: Sequence[ReferencePair]) -> dict[str, list[str]]:
    """Each team flagged ``reference_clone``: the references and probes it near-duplicates, by
    name, sorted (ruling R-REFERENCE-CLONE). A team that matches none is not listed."""

    clones: dict[str, set[str]] = {}
    for pair in found:
        if pair.near_duplicate:
            clones.setdefault(pair.team, set()).add(pair.reference)
    return {team: sorted(names) for team, names in sorted(clones.items())}


def record_pairs(
    journal: Path,
    round_id: str,
    found: Sequence[Pair],
    *,
    reference: str,
    references: Sequence[ReferencePair] = (),
) -> journal_module.Record:
    """Journal every pair of the round as one ``near_duplicate`` record, with every team against
    every reference and probe (``reference_pairs``) and the teams flagged ``reference_clone``."""

    return journal_module.append(
        journal,
        NEAR_DUPLICATE,
        {
            "round_id": round_id,
            "reference": reference,
            "thresholds": {
                "cosine": POLICY.similarity.cosine_threshold,
                "residual_correlation": POLICY.similarity.residual_correlation_threshold,
                "residual_cosine_floor": POLICY.similarity.residual_cosine_floor,
            },
            "pairs": [pair.as_dict() for pair in found],
            "flagged": [[pair.a, pair.b] for pair in found if pair.near_duplicate],
            "reference_pairs": [pair.as_dict() for pair in references],
            REFERENCE_CLONE: reference_clones(references),
        },
    )


# --------------------------------------------------------------------------------------------------
# the diverge directive


def diverge_text(
    families: Sequence[str], *, reference: bool = False, policy: Policy = POLICY
) -> str:
    """The diverge directive naming ``families`` (family ids) by their official labels, in
    taxonomy order, and nothing else: no team, no signal, no number. With ``reference`` (ruling
    R-REFERENCE-CLONE) it says the books resembled one of the organizer's references or probes --
    naming none of them -- and that such a team is not eligible for a finalist slot; ``families``
    may then be empty (no team partner above it)."""

    if isinstance(families, str):
        raise UniquenessError("families is a sequence of family ids, not one string")
    known = dict(policy.taxonomy.families)
    official = dict(POLICY.taxonomy.families)
    chosen = list(families)
    if not reference and not chosen:
        raise UniquenessError("a diverge directive names a family, or a reference clone")
    if len(set(chosen)) != len(chosen) or any(f not in known for f in chosen):
        raise UniquenessError(f"families must be distinct taxonomy family ids: {chosen!r}")
    for family in chosen:
        label = known[family]
        if official.get(family) != label or _LABEL_FORBIDDEN.search(label):
            raise UniquenessError(
                f"the label of {family} must be its official taxonomy label, with no digit, '; ' "
                f"or '.': {label!r:.80}"
            )
    labels = _LABEL_SEPARATOR.join(known[f] for f in family_ids(policy) if f in chosen)
    if not reference:
        return _DIVERGE.format(labels=labels)
    return _DIVERGE_REFERENCE + (_ALSO_A_TEAM.format(labels=labels) if chosen else "")


def diverge_prompt_block(text: str, *, policy: Policy = POLICY) -> str:
    """A journaled diverge directive as one line of a segment prompt, only if it is exactly what
    :func:`diverge_text` produces for the labels it names, with or without the reference clause
    (else ``UniquenessError``)."""

    if not isinstance(text, str):
        raise UniquenessError(f"a directive is text, not {type(text).__name__}")
    by_label = {label: family for family, label in policy.taxonomy.families}
    reference = text.startswith(_DIVERGE_REFERENCE)
    match = _LABELS_TAIL.search(text)
    labels = [] if match is None else match.group(1).split(_LABEL_SEPARATOR)
    if all(label in by_label for label in labels):
        try:
            again = diverge_text(
                [by_label[label] for label in labels], reference=reference, policy=policy
            )
        except UniquenessError:
            again = None
        if again == text:
            return text
    raise UniquenessError("not a directive that diverge_text produced; it is not sent")


def diverge_directives(
    ranked: Sequence[Score],
    found: Sequence[Pair],
    theses: Mapping[str, Mapping[str, object]],
    *,
    clones: Mapping[str, Sequence[str]] | None = None,
    policy: Policy = POLICY,
) -> dict[str, str]:
    """The diverge directive of every team ranked below a near-duplicate partner: the text names
    the primary family labels its higher-ranked partners registered (``theses``: the theses in
    force, by team); and of every team flagged ``reference_clone`` (``clones``,
    :func:`reference_clones`), whose text says so, naming no reference (R-REFERENCE-CLONE)."""

    position = {item.team: number for number, item in enumerate(ranked)}
    partners: dict[str, set[str]] = {}
    for pair in found:
        if not pair.near_duplicate:
            continue
        if pair.a not in position or pair.b not in position:
            raise UniquenessError(f"the pair {pair.a}/{pair.b} is not in the ranking")
        lower, higher = sorted((pair.a, pair.b), key=lambda team: position[team], reverse=True)
        thesis = theses.get(higher)
        if thesis is None:
            raise UniquenessError(f"{higher} has no thesis in force to name its family")
        partners.setdefault(lower, set()).add(str(thesis["primary_family"]))
    flagged = set(clones or {})
    strangers = sorted(flagged - set(position))
    if strangers:
        raise UniquenessError(f"the reference clones {strangers} are not in the ranking")
    return {
        team: diverge_text(sorted(partners.get(team, ())), reference=team in flagged, policy=policy)
        for team in sorted(set(partners) | flagged)
    }


def directive_digest(payload: Mapping[str, object]) -> str:
    """The sha256 of a ``directive_issued`` payload's canonical JSON -- the journal's own form
    (``sort_keys``, separators ``(",", ":")``, ASCII, no NaN): what a withdrawal names."""

    body = json.dumps(
        dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return hashlib.sha256(body.encode()).hexdigest()


def is_withdrawal(payload: Mapping[str, object]) -> bool:
    """Whether a ``directive_issued`` payload is a diverge withdrawal (it is never sent)."""

    return payload.get("kind") == DIVERGE and "withdraws" in payload


def diverge_in_force(records: Sequence[journal_module.Record]) -> list[int]:
    """The indices into ``records`` (journal order) of the diverge directives in force: each
    ``directive_issued`` of kind diverge that is not a withdrawal, unless a withdrawal journaled
    after it names its :func:`directive_digest`. A withdrawal reaches only the directives
    journaled before it -- one re-issued after it is in force again (ruling R-DIVERGE-WITHDRAW)."""

    live: dict[str, list[int]] = {}
    for index, record in enumerate(records):
        payload = record.payload
        if record.event_type != DIRECTIVE_ISSUED or payload.get("kind") != DIVERGE:
            continue
        if is_withdrawal(payload):
            live.pop(str(payload["withdraws"]), None)
        else:
            live.setdefault(directive_digest(payload), []).append(index)
    return sorted(index for indices in live.values() for index in indices)


def directives_in_force(
    journal: Path, round_id: str, *, for_round: str | None = None
) -> list[tuple[dict, str]]:
    """``(payload, directive_digest(payload))`` of every diverge directive of ``round_id`` (for
    ``for_round``, or any) in force (:func:`diverge_in_force`), in journal order."""

    records = journal_module.read(journal)
    found: list[tuple[dict, str]] = []
    for index in diverge_in_force(records):
        payload = records[index].payload
        if payload.get("round_id") != round_id or (
            for_round is not None and payload.get("for_round") != for_round
        ):
            continue
        found.append((dict(payload), directive_digest(payload)))
    return found


def check_target(
    journal: Path, round_id: str, for_round: str, *, retarget: bool = False
) -> list[tuple[dict, str]]:
    """The round's diverge directives in force (every target), once ``for_round`` is checked as
    their target (re-review N8): a round name, not ``round_id``, not a round opened before it;
    and the target of every directive in force unless they are re-targeted explicitly
    (``retarget``). ``rank`` checks this before it journals anything."""

    if not isinstance(for_round, str) or not _ROUND.fullmatch(for_round) or for_round == round_id:
        raise UniquenessError(
            f"for_round must name the research round the directive targets, not {for_round!r}"
        )
    opened = {
        str(record.payload.get("round_id")): index
        for index, record in enumerate(journal_module.read(journal))
        if record.event_type == "round_opened"
    }
    if for_round in opened and opened[for_round] <= opened.get(round_id, -1):
        raise UniquenessError(
            f"for_round {for_round!r} opened before round {round_id}: a diverge directive is for "
            "a round after the one ranked"
        )
    standing = directives_in_force(journal, round_id)
    elsewhere = sorted({str(payload.get("for_round")) for payload, _ in standing} - {for_round})
    if elsewhere and not retarget:
        raise UniquenessError(
            f"round {round_id}'s diverge directives in force target {elsewhere}, not "
            f"{for_round}: rank with --for-round {elsewhere[0]}, or re-target them explicitly "
            "(--retarget withdraws them)"
        )
    return standing


def issue_directives(
    round_id: str,
    directives: Mapping[str, str],
    stages: Mapping[str, TeamStage],
    *,
    journal: Path,
    final: bool,
    for_round: str,
    retarget: bool = False,
) -> dict[str, str]:
    """Bring the round's diverge directives for ``for_round`` to exactly ``directives`` -- what
    the latest ranking warrants (review M8 and ruling R-DIVERGE-WITHDRAW): idempotent, and safe to
    run again after a crash.

    - ``for_round`` is a round after ``round_id``: not ``round_id`` itself, nor a round opened
      before it (re-review N8).
    - The round's directives in force all target ``for_round``, or are re-targeted explicitly
      (``retarget``): each one for another round is then withdrawn, and the warranted ones are
      issued for ``for_round``. Without ``retarget`` a ranking for another target round than the
      directives in force is refused -- never a silent second target (re-review N8).
    - A crash part-way through a re-target (re-review O3) can leave some or all of the old
      directives withdrawn and the new ones not issued yet -- never two targets, because every
      withdrawal is journaled before any new directive. Running the same ranking again with
      ``retarget`` heals it whatever the crash left. Without ``retarget`` a re-run heals it only
      once every withdrawal was journaled (nothing targets another round any more); while an old
      directive is still in force it is refused, with the instruction to re-target.
    - Every directive passes the guard, and every team concerned has a stage, before anything is
      journaled.
    - A directive in force with the same team and text is not journaled again.
    - A directive in force that the ranking no longer warrants is withdrawn (the record below),
      and its team's file says so.
    - A new directive is journaled as ``directive_issued`` before its file is written, so the
      runner's prompt carries it whatever happens to the lane; ``DIRECTIVE-diverge-<round>.json``
      is (re)written. A lane that cannot take a file is an ``incident`` (``lane_artifact``) and
      the other teams still get theirs.

    Refused after the final round: a diverge directive is for the round that follows. Returns
    each team's status: ``issued``, ``already``, ``withdrawn`` or ``lane_artifact``."""

    if final:
        raise UniquenessError("no diverge directive after the final round: none follows it")
    in_force = check_target(journal, round_id, for_round, retarget=retarget)
    for text in directives.values():
        diverge_prompt_block(text)  # the guard, again, on what is about to reach the team
    concerned = set(directives) | {str(payload["team"]) for payload, _ in in_force}
    missing = sorted(concerned - set(stages))
    if missing:
        raise UniquenessError(f"{missing} have no stage to receive their directive")
    status: dict[str, str] = {}
    kept: set[tuple[str, str]] = set()
    targets: dict[str, str] = {}  # a withdrawn-only team's file names the round it targeted
    for payload, digest in in_force:
        team = str(payload["team"])
        if payload.get("for_round") == for_round and directives.get(team) == payload.get("text"):
            kept.add((team, str(payload["text"])))
            continue
        journal_module.append(
            journal,
            DIRECTIVE_ISSUED,
            {
                "round_id": round_id,
                "team": team,
                "kind": DIVERGE,
                "for_round": payload.get("for_round"),
                "withdraws": digest,
            },
        )
        status[team] = "withdrawn"
        targets[team] = str(payload.get("for_round"))
    for team, text in sorted(directives.items()):
        if (team, text) in kept:
            status[team] = "already"
            continue
        journal_module.append(
            journal,
            DIRECTIVE_ISSUED,
            {
                "round_id": round_id,
                "team": team,
                "kind": DIVERGE,
                "for_round": for_round,
                "text": text,
            },
        )
        status[team] = "issued"
    for team in sorted(status):
        body = {
            "schema": DIRECTIVE_SCHEMA,
            "kind": DIVERGE,
            "round": round_id,
            "for_round": for_round if team in directives else targets.get(team, for_round),
            "text": directives.get(team),
            "withdrawn": team not in directives,
        }
        data = (json.dumps(body, sort_keys=True, indent=2) + "\n").encode()
        try:
            write_feedback(stages[team], DIRECTIVE_FILE.format(round=round_id), data)
        except LaneArtifactError as error:
            journal_module.append(
                journal,
                journal_module.INCIDENT,
                {"round_id": round_id, "team": team, "kind": "lane_artifact", "detail": str(error)},
            )
            status[team] = "lane_artifact"
    return status


__all__ = [
    "DIRECTIVE_FILE",
    "DIRECTIVE_ISSUED",
    "DIVERGE",
    "NEAR_DUPLICATE",
    "REFERENCE_CLONE",
    "UNDEFINED_RHO",
    "Pair",
    "ReferencePair",
    "UniquenessError",
    "check_target",
    "diverge_directives",
    "diverge_prompt_block",
    "diverge_text",
    "directive_digest",
    "directives_in_force",
    "diverge_in_force",
    "is_withdrawal",
    "issue_directives",
    "near_dup_lookup",
    "near_duplicates",
    "pairs",
    "record_pairs",
    "reference_clones",
    "reference_pairs",
]
