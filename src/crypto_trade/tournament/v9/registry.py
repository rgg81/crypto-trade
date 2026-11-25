"""The thesis registry and its collision review (spec §8.2; organizer-only, never in the team kit).

Before any research, every team registers a thesis. ``thesis.py`` validates it (ruling R-THESIS: it
is the one validator, shared with the kit's ``t9 thesis check|register``); this module makes sure
that no two teams set out to research the same strategy. The review runs in five steps.

1. **The rule** (``deterministic_collisions``). Two theses collide when they share a primary family
   and either their signal tokens overlap with a Jaccard of at least
   ``POLICY.taxonomy.jaccard_collision``, or they trade the same direction on the same ``data_used``
   set. Every other same-family pair goes to review, whatever its Jaccard (ruling
   R-REVIEW-ALL-SAME-FAMILY): a lexical rule cannot see that "close" and "price" are one input.
   ``POLICY.taxonomy.jaccard_review_floor`` is therefore no longer read here. The family is the
   team's own label, so a pair across families goes to review too when its signal tokens overlap
   at ``jaccard_collision`` or more, or are the very same tokens (ruling R-CROSS-FAMILY, Task 38):
   a thesis relabelled into another family cannot escape the review. Such a pair never collides
   by the rule alone, only by the reviewers' (or the orchestrator's) verdict.
2. **The review** (``reviewer_input``, ``parse_reviewer_verdict``, ``run_collision_review``). Two
   independent reviewers judge every review pair, each in a session of its own.
   - A reviewer sees the contents of the theses and nothing else, under labels T1..Tn. The salt
     shuffles the labels, with a different shuffle for each reviewer.
   - Every thesis string is normalised (NFKC, invisible and control characters dropped). Team ids,
     stage tokens and paths are then scrubbed from it.
   - Each scrubbed value, and then the composed text, is checked again before anything is sent. The
     label -> slot map never enters the text.
   - A reply counts only when it is strict JSON that judges exactly the pairs asked.
3. **The judgement** (``judge``), which takes no salt. The rule's collisions and the review's are
   merged. A pair the reviewers disagree on is flagged (``disagreements``). It stays undecided until
   the orchestrator rules on it, and the orchestrator rules before any priority exists: whoever
   decides a split pair cannot know whom the decision displaces.
4. **The resolution** (``resolve``). The salt must match the commitment journaled at
   ``round_opened`` (``priority_commitment``). Seating goes in this order:
   - Teams are seated by the salted priority ``sha256(salt || team)``; the higher digest wins.
   - The unchanged incumbents are seated first, then the candidates from the highest priority down.
   - A candidate is seated unless it collides with a seated thesis, or its family already seats
     ``max_teams_per_family`` theses. The second case is a collision too, with reason
     ``family_cap``.
   - A candidate with a standing thesis whose new one fails falls back to the standing thesis. This
     happens at once, before any lower-priority candidate, and only if the standing thesis clears
     the same two tests.
   - A displaced candidate gets a directive and a credited re-thesis while it has loops left. One
     displaced after ``POLICY.budget.max_rethesis_loops`` loops proceeds with its last registered
     thesis, flagged ``unresolved_collision`` (ruling R-STUCK-THESIS). It is never removed.
   - The salt is revealed in the ``collision_resolved`` payload.
5. **The directive** (``directive_text``, ``directive_prompt_block``). It names the taken families
   by their official labels, never a team, a signal or a thesis, and states the loop.

**Rounds** (ruling R-JOINT-REREGISTRATION). ``Registry`` holds each team's entry, and
``Registry.case`` builds the next review from it.
- A team that does not register again is an *incumbent*. It keeps its thesis, is never displaced,
  and is never reviewed against another incumbent again.
- Every registration of a step is reviewed in one joint batch. That includes a re-registration from
  round 2 on, a re-thesis in a loop, and the last thesis of a displaced team that did not register.
- A changer's standing thesis enters the batch too, as the slot ``<team>/standing``. One review then
  yields every verdict its fallback needs.
- ``Registry.advance`` applies a final resolution. ``Registry.open_round`` resets the loop counters
  for a new round.

**One canonical form, on one path** (rulings R-THESIS-CANONICAL, R-ONE-THESIS-PATH,
R-THESIS-ASCII). Every thesis that enters the registry goes through ``thesis.check``, the same call
the kit's ``t9 thesis check|register`` makes. It is canonicalised, then validated in that form,
which must be printable ASCII after NFKC. The registry stores, compares and shows only that form.
An edit a reader cannot see changes nothing:
- a fullwidth letter, a trailing or doubled space;
- a reordered or repeated list item.
An invisible character is refused on both sides, with its code point named. A pair's cache key is
built from ``review_digest``: the sha256 of the canonical JSON of exactly what the reviewer is
shown, the canonical form after the blindness scrub.

**A flagged team sits off the cap** (ruling R-STUCK-OFF-CAP). A team ``unresolved_collision`` keeps
its thesis in force. It counts toward no family's cap and blocks no seat or fallback, and its own
fallback always stands. It stays in every payload, flag included. Its settled theses are never
paired, so they are never sent to a reviewer (ruling R-NO-REVIEW-OFF-CAP): no verdict on them could
change a seat.

**The verdict cache** (ruling R-VERDICT-CACHE). A pair's verdicts, the orchestrator's ruling
included, are keyed by its two review digests, sorted. A pair whose two theses were judged before is
never sent again: it reuses that judgement, so loops cost no review call and a flipping reviewer
cannot change an outcome. Only a pair with a changed thesis is asked. The cache is registry state:
- it is kept across rounds;
- it is journaled whole in every ``collision_resolved`` and ``registry_frozen`` payload;
- ``Registry.replay`` rebuilds it, with the entries, from the journaled steps.

**What is not here.** The runner journals; this module only builds the payloads for
``thesis_registered``, ``registry_frozen``, ``collision_resolved`` and ``directive_issued``. The
production reviewer callable (a pinned, no-tool CLI session) is not built here either:
``run_collision_review`` documents its contract and takes it as an argument.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Literal, NamedTuple

from crypto_trade.tournament.v9.policy import POLICY, Policy
from crypto_trade.tournament.v9.runtime import PROMPTS_DIR, render_template
from crypto_trade.tournament.v9.thesis import (
    MAX_TEXT_CHARS,
    THESIS_FIELDS,
    canonical_thesis,
    family_ids,
    signal_tokens,
)
from crypto_trade.tournament.v9.thesis import check as check_thesis

REVIEWER_PROMPT = "collision_reviewer.md"
# The round runner's salts are at least this long (round.MIN_SALT_BYTES; a test pins the two
# together). A priority salt is the same kind of secret, and short salts can be searched.
MIN_SALT_BYTES = 16
SEATS = (1, 2)  # the two independent reviewers
REASON_MAX_CHARS = MAX_TEXT_CHARS  # a reviewer's or the orchestrator's reason: a thesis-sized text
MAX_REPLY_DEPTH = 64  # nesting a reviewer's reply may have (a verdict list needs 2)
VERDICT_KEYS = ("a", "b", "collide", "reason")
STANDING = "/standing"  # the slot of a changer's standing thesis is "<team>/standing"
# The key of the priority commitment in the ``round_opened`` payload (the runner writes it there,
# Task 29); ``Registry.replay`` checks every step's salt against it.
ROUND_OPENED_COMMITMENT = "priority_commitment"

Reason = Literal["deterministic", "review", "family_cap"]
REASONS: tuple[str, ...] = ("deterministic", "review", "family_cap")
Status = Literal["seated", "displaced", "unresolved_collision"]
STATUSES: tuple[str, ...] = ("seated", "displaced", "unresolved_collision")
IN_FORCE: tuple[str, ...] = ("seated", "unresolved_collision")  # a thesis the team works from

_TEAM_ID = re.compile(r"(?:team|canary)-[0-9]{2}")  # POLICY.teams, and rehearsal canaries
_SLOT = re.compile(rf"({_TEAM_ID.pattern})((?:{STANDING})?)")
_HEX = re.compile(r"(?:[0-9a-f]{2})+")
# What a reviewer must never see. The patterns are deliberately wider than the things they guard,
# and they run on NFKC-normalised text with invisible characters dropped:
# - a team id, spelled any way ("Team_03", "team no. 3"), as a whole token: never inside a word,
#   so "out of steam 2 weeks" stays (R-THESIS-ASCII leaves only ASCII to match);
# - any long hex run (a stage token is 32 hex digits), anywhere;
# - any path: absolute or home, of two or more parts, "$VAR/..", "//..", "scheme://.." or a drive,
#   starting a token.
# Scrubbing a little too much costs a reviewer nothing. The team separator stops at six characters
# so that two neighbouring JSON list items never join into a match.
_TEAM_MENTION = re.compile(
    r"(?<![A-Za-z0-9])(?:team|canary)[\W_]{0,6}(?:(?:no|nr|num|number)[\W_]{0,6})?[0-9]+",
    re.IGNORECASE,
)
_HEX_RUN = re.compile(r"[0-9a-fA-F]{32,}")
_PATH = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9+.-]*://\S*"
    r"|(?<![A-Za-z0-9])\$\{?[A-Za-z_]\w*\}?(?:/[\w.-]+)+/?"
    r"|(?<![\w/~])~[\w.-]*(?:/[\w.-]+)+/?"
    r"|(?<![\w/~:])/+[\w.-]+(?:/+[\w.-]+)+/?"
    r"|\b[A-Za-z]:\\[^\s\"]+"
)
_FENCE = re.compile(r"```json\s*(.*?)\s*```", re.DOTALL)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_LABEL = re.compile(r"T([1-9][0-9]*)")
_KEPT_CONTROLS = frozenset("\n\t\r")


class RegistryError(ValueError):
    """A thesis, a salt, a reviewer's reply or a resolution that the registry refuses."""


class ReplyParseError(RegistryError):
    """A reviewer's reply that does not parse, naming its ``seat``: the one call whose reply is
    unusable (the runner keeps every other seat's stored reply)."""

    def __init__(self, seat: int, message: str):
        super().__init__(message)
        self.seat = seat


class Verdict(NamedTuple):
    """One judgement of one pair: by a reviewer (over labels, then slots) or the orchestrator."""

    a: str
    b: str
    collide: bool
    reason: str


class Judged(NamedTuple):
    """One verdict without its pair: what the cache keeps."""

    collide: bool
    reason: str


@dataclasses.dataclass(frozen=True)
class CachedVerdict:
    """Both reviewers' verdicts on a pair of theses, and the orchestrator's ruling when they split
    (ruling R-VERDICT-CACHE).
    - The key is the two thesis digests, sorted, so it is the same whichever slot holds which
      thesis.
    - Only a final judgement is cached: a split always carries its ruling."""

    theses: tuple[str, str]
    first: Judged
    second: Judged
    decision: Judged | None = None

    def __post_init__(self) -> None:
        theses = tuple(self.theses)
        if (
            len(theses) != 2
            or list(theses) != sorted(theses)
            or not all(isinstance(digest, str) and _DIGEST.fullmatch(digest) for digest in theses)
        ):
            raise RegistryError("a cached verdict is keyed by two sorted thesis sha256 digests")
        object.__setattr__(self, "theses", theses)
        for name in ("first", "second", "decision"):
            value = getattr(self, name)
            if value is None and name == "decision":
                continue
            if not isinstance(value, tuple) or len(value) != 2 or not isinstance(value[0], bool):
                raise RegistryError(f"a cached verdict's {name} is (collide, reason)")
            object.__setattr__(self, name, Judged(value[0], _reason(value[1], f"cached {name}")))
        split = self.first.collide != self.second.collide
        if split != (self.decision is not None):
            raise RegistryError(
                "a cached verdict carries a ruling exactly when the reviewers split"
            )

    @property
    def collide(self) -> bool:
        return self.decision.collide if self.decision is not None else self.first.collide

    def as_dict(self) -> dict:
        def judged(value: Judged | None) -> dict | None:
            return None if value is None else {"collide": value.collide, "reason": value.reason}

        return {
            "theses": list(self.theses),
            "first": judged(self.first),
            "second": judged(self.second),
            "decision": judged(self.decision),
        }

    @classmethod
    def from_dict(cls, raw: object) -> CachedVerdict:
        try:
            decision = raw["decision"]  # type: ignore[index]
            return cls(
                tuple(raw["theses"]),  # type: ignore[index,arg-type]
                Judged(raw["first"]["collide"], raw["first"]["reason"]),  # type: ignore[index]
                Judged(raw["second"]["collide"], raw["second"]["reason"]),  # type: ignore[index]
                None if decision is None else Judged(decision["collide"], decision["reason"]),
            )
        except (KeyError, TypeError) as error:
            raise RegistryError(f"a malformed cached verdict ({error!s:.80})") from error


VerdictCache = Mapping[tuple[str, str], CachedVerdict]


@dataclasses.dataclass(frozen=True)
class Collision:
    """A pair of slots that collides (``deterministic``, ``family_cap``) or must be reviewed
    (``review``)."""

    a: str
    b: str
    jaccard: float
    reason: Reason

    def __post_init__(self) -> None:
        if (self.a, self.b) != _pair(self.a, self.b):
            raise RegistryError(f"a collision names its slots in order: {self.a}, {self.b}")
        if not isinstance(self.jaccard, float) or not 0.0 <= self.jaccard <= 1.0:
            raise RegistryError(f"a Jaccard is a float in [0, 1]: {self.jaccard!r}")
        if self.reason not in REASONS:
            raise RegistryError(f"a collision reason is one of {', '.join(REASONS)}")

    def as_dict(self) -> dict:
        return {"a": self.a, "b": self.b, "jaccard": self.jaccard, "reason": self.reason}


@dataclasses.dataclass(frozen=True)
class Review:
    """A review pair, both reviewers' verdicts on it, and the orchestrator's when they split."""

    a: str
    b: str
    jaccard: float
    first: Verdict
    second: Verdict
    decision: Verdict | None = None
    # The verdicts were not asked for: they come from an earlier judgement of the same two theses,
    # in the cache or on another pair of this case (R-VERDICT-CACHE).
    reused: bool = False

    @property
    def agree(self) -> bool:
        return self.first.collide == self.second.collide

    @property
    def collide(self) -> bool | None:
        """The pair's outcome; None while a disagreement waits for the orchestrator."""

        if self.agree:
            return self.first.collide
        return None if self.decision is None else self.decision.collide

    @property
    def decided_by(self) -> Literal["reviewers", "orchestrator"] | None:
        if self.agree:
            return "reviewers"
        return None if self.decision is None else "orchestrator"

    def as_dict(self) -> dict:
        def judged(verdict: Verdict | None) -> dict | None:
            if verdict is None:
                return None
            return {"collide": verdict.collide, "reason": verdict.reason}

        return {
            "a": self.a,
            "b": self.b,
            "jaccard": self.jaccard,
            "first": judged(self.first),
            "second": judged(self.second),
            "agree": self.agree,
            "decision": judged(self.decision),
            "decided_by": self.decided_by,
            "collide": self.collide,
            "reused": self.reused,
        }


@dataclasses.dataclass(frozen=True)
class ReviewCase:
    """The slots one review judges, and what the registry knows about their teams.

    - Each slot holds a thesis. A team's own id holds its incumbent thesis or its new registration.
      ``<team>/standing`` holds a changer's standing thesis, its fallback.
    - ``incumbents`` are the unchanged teams, and ``standing`` the changers that have a fallback.
    - ``loops`` holds each candidate's re-thesis loops used so far.
    - ``cache`` holds the registry's verdicts so far: a pair whose two theses are in it is never
      asked again.
    - Theses are kept as JSON text: a case cannot be edited after it is built.
    """

    slots: tuple[tuple[str, str], ...]
    incumbents: frozenset[str]
    standing: frozenset[str]
    loops: Mapping[str, int]
    policy: Policy = POLICY
    cache: VerdictCache = dataclasses.field(default_factory=dict)
    flagged: frozenset[str] = frozenset()  # teams unresolved_collision: off the cap

    def __post_init__(self) -> None:
        names = [slot for slot, _ in self.slots]
        if names != sorted(set(names)):
            raise RegistryError("a case's slots are distinct and in order")
        checked = _checked({slot: json.loads(body) for slot, body in self.slots}, self.policy)
        teams = {slot for slot in checked if not slot.endswith(STANDING)}
        fallbacks = {_team_of(slot) for slot in checked if slot.endswith(STANDING)}
        if not set(self.incumbents) <= teams or set(self.incumbents) & set(self.standing):
            raise RegistryError("incumbents are teams of the case, never changers")
        if set(self.standing) != fallbacks or not fallbacks <= teams:
            raise RegistryError("every standing slot belongs to a changer with a new thesis")
        candidates = teams - set(self.incumbents)
        if set(self.loops) != candidates or not all(
            type(used) is int and 0 <= used <= self.policy.budget.max_rethesis_loops
            for used in self.loops.values()
        ):
            raise RegistryError(
                f"loops name every candidate, each 0 to {self.policy.budget.max_rethesis_loops}"
            )
        object.__setattr__(self, "incumbents", frozenset(self.incumbents))
        object.__setattr__(self, "standing", frozenset(self.standing))
        object.__setattr__(self, "loops", MappingProxyType(dict(sorted(self.loops.items()))))
        object.__setattr__(self, "cache", _frozen_cache(self.cache))
        if not set(self.flagged) <= set(self.incumbents) | set(self.standing):
            raise RegistryError(
                "a flagged team is an incumbent or a changer with a standing thesis"
            )
        object.__setattr__(self, "flagged", frozenset(self.flagged))

    @classmethod
    def build(
        cls,
        theses: Mapping[str, Mapping[str, object]],
        *,
        incumbents: Collection[str] = (),
        standing: Collection[str] = (),
        loops: Mapping[str, int] | None = None,
        policy: Policy = POLICY,
        cache: VerdictCache | None = None,
        flagged: Collection[str] = (),
    ) -> ReviewCase:
        """A case from slot -> thesis; ``loops`` defaults to 0 for every candidate."""

        checked = _checked(theses, policy)
        if loops is None:
            loops = {s: 0 for s in checked if s not in incumbents and STANDING not in s}
        return cls(
            slots=tuple((slot, _dump(checked[slot])) for slot in sorted(checked)),
            incumbents=frozenset(incumbents),
            standing=frozenset(standing),
            loops=dict(loops),
            policy=policy,
            cache=dict(cache or {}),
            flagged=frozenset(flagged),
        )

    @property
    def theses(self) -> dict[str, dict]:
        """Fresh copies of every slot's thesis."""

        return {slot: json.loads(body) for slot, body in self.slots}

    @property
    def settled(self) -> frozenset[str]:
        """The slots judged before: the incumbents' and the standing theses."""

        return self.incumbents | {team + STANDING for team in self.standing}

    @property
    def off_cap(self) -> frozenset[str]:
        """The settled slots of flagged teams, never paired (R-NO-REVIEW-OFF-CAP): a flagged
        incumbent's own slot, and a flagged changer's standing slot."""

        return frozenset(self.flagged & self.incumbents) | {
            team + STANDING for team in self.flagged & self.standing
        }

    @property
    def candidates(self) -> tuple[str, ...]:
        return tuple(sorted(self.loops))

    @property
    def digests(self) -> dict[str, str]:
        return {slot: thesis_digest(json.loads(body)) for slot, body in self.slots}

    @property
    def review_digests(self) -> dict[str, str]:
        """Each slot's ``review_digest``: what its verdicts are cached under."""

        return {slot: review_digest(json.loads(body)) for slot, body in self.slots}


@dataclasses.dataclass(frozen=True)
class Judgement:
    """The collisions of a case once reviewed; salt-free, so it reveals no priority. The
    orchestrator rules on ``undecided`` pairs here, before the salt is used."""

    case: ReviewCase
    pairwise: tuple[Collision, ...]  # the rule's collisions and the reviewed pairs ruled colliding
    reviews: tuple[Review, ...]

    @property
    def disagreements(self) -> tuple[Review, ...]:
        """Every pair the reviewers split on, decided by the orchestrator or not: always shown."""

        return tuple(review for review in self.reviews if not review.agree)

    @property
    def undecided(self) -> tuple[Review, ...]:
        return tuple(review for review in self.reviews if review.collide is None)

    @property
    def final(self) -> bool:
        return not self.undecided


@dataclasses.dataclass(frozen=True)
class Displacement:
    """A candidate whose new thesis was not seated, and what follows for it."""

    team: str
    family: str  # the new thesis's primary family
    reason: Reason
    by: tuple[str, ...]  # the seated teams it yields to, highest priority first
    # its family, every full one and the family of every thesis it overlaps (R-CROSS-FAMILY), in
    # taxonomy order
    taken_families: tuple[str, ...]
    fallback: bool  # its standing thesis was seated instead
    loop: int | None  # the directive's re-thesis loop; None when its loops are spent
    unresolved: bool  # loops spent, no fallback: it proceeds flagged ``unresolved_collision``

    def as_dict(self) -> dict:
        return {
            "team": self.team,
            "family": self.family,
            "reason": self.reason,
            "by": list(self.by),
            "taken_families": list(self.taken_families),
            "fallback": self.fallback,
            "loop": self.loop,
            "unresolved_collision": self.unresolved,
        }


@dataclasses.dataclass(frozen=True)
class Outcome:
    salt: str
    commitment: str
    priorities: Mapping[str, str]  # team -> sha256(salt || team)
    kept: tuple[str, ...]  # the teams seated, in seating order: incumbents, then by priority
    seated: Mapping[str, str]  # team -> the slot it holds (its id, or its standing slot)
    displaced: tuple[Displacement, ...]  # in priority order
    cap_collisions: tuple[Collision, ...]
    off_cap: tuple[str, ...] = ()  # seated flagged teams: counted toward no cap, blocking nothing


@dataclasses.dataclass(frozen=True)
class Resolution:
    """A judged case, seated once final. While a disagreement is undecided, ``outcome`` is None, and
    then nothing salted exists. ``kept``, ``displaced``, ``priorities``, ``order``, ``reveal`` and
    ``payload`` all raise: nothing is decided silently."""

    judgement: Judgement
    outcome: Outcome | None

    @property
    def case(self) -> ReviewCase:
        return self.judgement.case

    @property
    def reviews(self) -> tuple[Review, ...]:
        return self.judgement.reviews

    @property
    def disagreements(self) -> tuple[Review, ...]:
        return self.judgement.disagreements

    @property
    def undecided(self) -> tuple[Review, ...]:
        return self.judgement.undecided

    @property
    def final(self) -> bool:
        return self.outcome is not None

    @property
    def collisions(self) -> tuple[Collision, ...]:
        """Every collision: the pairwise ones and, once seated, the ``family_cap`` ones."""

        extra = self.outcome.cap_collisions if self.outcome is not None else ()
        return tuple(sorted((*self.judgement.pairwise, *extra), key=_collision_key))

    @property
    def priorities(self) -> Mapping[str, str]:
        return self._outcome().priorities

    @property
    def order(self) -> tuple[str, ...]:
        """The candidates, highest priority first."""

        ranks = self._outcome().priorities
        return tuple(sorted(self.case.candidates, key=lambda t: (ranks[t], t), reverse=True))

    @property
    def kept(self) -> tuple[str, ...]:
        return self._outcome().kept

    @property
    def seated(self) -> Mapping[str, str]:
        return self._outcome().seated

    @property
    def displaced(self) -> tuple[Displacement, ...]:
        return self._outcome().displaced

    @property
    def unresolved(self) -> tuple[str, ...]:
        return tuple(entry.team for entry in self.displaced if entry.unresolved)

    @property
    def off_cap(self) -> tuple[str, ...]:
        """The flagged teams seated off the cap (R-STUCK-OFF-CAP)."""

        return self._outcome().off_cap

    @property
    def reveal(self) -> dict:
        """The reveal: the salt, the commitment it must match, and every team's priority."""

        outcome = self._outcome()
        return {
            "salt": outcome.salt,
            "commitment": outcome.commitment,
            "priorities": dict(sorted(outcome.priorities.items())),
        }

    def displacement(self, team: str) -> Displacement:
        for entry in self.displaced:
            if entry.team == team:
                return entry
        raise RegistryError(f"{team} was not displaced")

    def directive_payloads(self) -> list[dict]:
        """The ``directive_issued`` payloads: one per displaced team with a loop left."""

        policy = self.case.policy
        return [directive_payload(d, policy=policy) for d in self.displaced if d.loop is not None]

    @property
    def cache_after(self) -> VerdictCache:
        """The registry's verdict cache after this step: the case's cache, and every pair asked
        here, keyed by its two thesis digests (R-VERDICT-CACHE). Only a final resolution has one."""

        self._outcome()
        digests = self.case.review_digests
        cache = dict(self.case.cache)
        for item in self.reviews:
            if item.reused:
                continue

            def judged(verdict: Verdict | None) -> Judged | None:
                return None if verdict is None else Judged(verdict.collide, verdict.reason)

            key = _key(digests[item.a], digests[item.b])
            cache[key] = CachedVerdict(
                key, judged(item.first), judged(item.second), judged(item.decision)
            )
        return _frozen_cache(cache)

    def record(self) -> dict:
        """The ``collision_resolved`` payload without the reviewers' evidence. ``Registry.replay``
        rebuilds a registry from these and checks each against its replay."""

        outcome = self._outcome()
        case = self.case
        theses = case.theses
        return {
            **self.reveal,
            "order": list(self.order),
            "incumbents": sorted(case.incumbents),
            "standing": sorted(case.standing),
            "loops": dict(case.loops),
            "registrations": {team: theses[team] for team in case.candidates},
            "theses": {
                slot: {"thesis_sha256": digest, "primary_family": theses[slot]["primary_family"]}
                for slot, digest in sorted(case.digests.items())
            },
            "collisions": [item.as_dict() for item in self.collisions],
            "reviews": [item.as_dict() for item in self.reviews],
            "disagreements": [[item.a, item.b] for item in self.disagreements],
            "kept": list(outcome.kept),
            "seated": dict(sorted(outcome.seated.items())),
            "displaced": [item.as_dict() for item in outcome.displaced],
            "unresolved_collision": list(self.unresolved),
            "off_cap": list(outcome.off_cap),
            "verdict_cache": [entry.as_dict() for entry in self.cache_after.values()],
        }

    def payload(self, review: ReviewRun) -> dict:
        """The ``collision_resolved`` payload. It holds:
        - the reveal (salt, commitment, every priority);
        - the case: the incumbents, the standing changers, the loops, the candidates' registrations
          and every slot's digest;
        - every collision, and every review with both verdicts, the orchestrator's ruling and
          whether it was reused;
        - the reviewers' evidence;
        - where each team is seated, and the displaced teams with their fallback, directive loop and
          ``unresolved_collision`` flag, plus the flagged teams;
        - the whole verdict cache after this step (R-VERDICT-CACHE).
        A restart rebuilds the registry from these (``Registry.replay``). ``review`` must be the run
        whose verdicts this resolution asked for."""

        asked = [item for item in self.reviews if not item.reused]
        used = (
            sorted((item.a, item.b) for item in asked),
            sorted(item.first for item in asked),
            sorted(item.second for item in asked),
        )
        ran = (sorted(review.pairs), sorted(review.first), sorted(review.second))
        if used != ran or len(review.seats) != (len(SEATS) if asked else 0):
            raise RegistryError("the review run is not the one this resolution used")
        return {**self.record(), "reviewers": review.evidence()}

    def _outcome(self) -> Outcome:
        if self.outcome is None:
            pairs = ", ".join(f"{item.a}/{item.b}" for item in self.undecided)
            raise RegistryError(
                f"the reviewers disagree on {pairs}; the orchestrator must rule on each before "
                "anything is decided"
            )
        return self.outcome


@dataclasses.dataclass(frozen=True)
class SeatRun:
    """One reviewer's session: the prompt it got, its label map, its raw reply, and its verdicts
    mapped back to slots."""

    seat: int
    prompt: str
    labels: Mapping[str, str]  # label -> slot
    reply: str
    verdicts: tuple[Verdict, ...]

    def evidence(self) -> dict:
        return {
            "seat": self.seat,
            "prompt_sha256": hashlib.sha256(self.prompt.encode("utf-8")).hexdigest(),
            "labels": dict(sorted(self.labels.items(), key=lambda item: _label_number(item[0]))),
            "reply": self.reply,
        }


@dataclasses.dataclass(frozen=True)
class ReviewRun:
    """Both reviewers' sessions over the review pairs; no seats when there was nothing to review."""

    pairs: tuple[tuple[str, str], ...]
    seats: tuple[SeatRun, ...]

    def __post_init__(self) -> None:
        numbers = tuple(seat.seat for seat in self.seats)
        if numbers != (SEATS if self.pairs else ()):
            raise RegistryError(
                f"a review run has both seats {SEATS}, in order, when it has pairs, and none "
                f"otherwise: {numbers} for {len(self.pairs)} pair(s)"
            )

    @property
    def first(self) -> tuple[Verdict, ...]:
        return self.seats[0].verdicts if self.seats else ()

    @property
    def second(self) -> tuple[Verdict, ...]:
        return self.seats[1].verdicts if self.seats else ()

    def evidence(self) -> list[dict]:
        return [seat.evidence() for seat in self.seats]


@dataclasses.dataclass(frozen=True)
class Unresolved:
    """Why a team proceeds with a thesis that still collides (ruling R-STUCK-THESIS)."""

    family: str
    reason: Reason
    by: tuple[str, ...]
    loops: int

    def as_dict(self) -> dict:
        return {
            "family": self.family,
            "reason": self.reason,
            "by": list(self.by),
            "loops": self.loops,
        }


@dataclasses.dataclass(frozen=True)
class Entry:
    """A team's registration.
    - ``seated``: its thesis is in force.
    - ``displaced``: its last thesis is not in force, and it holds a re-thesis directive.
    - ``unresolved_collision``: its last thesis is in force, flagged. The thesis is JSON text."""

    thesis_json: str
    status: Status = "seated"
    loops: int = 0  # re-thesis loops used this round
    unresolved: Unresolved | None = None

    @property
    def thesis(self) -> dict:
        return json.loads(self.thesis_json)

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "loops": self.loops,
            "thesis_sha256": thesis_digest(self.thesis),
            "primary_family": self.thesis["primary_family"],
            "unresolved_collision": None if self.unresolved is None else self.unresolved.as_dict(),
            "thesis": self.thesis,
        }


@dataclasses.dataclass(frozen=True)
class Registry:
    """Every team's ``Entry``, and the verdict cache. Round 1 starts from ``Registry()``;
    ``Registry.of`` seats theses."""

    entries: Mapping[str, Entry] = dataclasses.field(default_factory=dict)
    policy: Policy = POLICY
    cache: VerdictCache = dataclasses.field(default_factory=dict)  # R-VERDICT-CACHE

    def __post_init__(self) -> None:
        if not isinstance(self.entries, Mapping):
            raise RegistryError("a registry's entries are a mapping of team id -> Entry")
        max_loops = self.policy.budget.max_rethesis_loops
        for team, entry in self.entries.items():
            _team(team)
            if not isinstance(entry, Entry) or entry.status not in STATUSES:
                raise RegistryError(f"{team}: an entry is an Entry with a status of {STATUSES}")
            _checked({team: json.loads(entry.thesis_json)}, self.policy)
            low = 1 if entry.status == "displaced" else 0  # a displaced team holds a directive
            if type(entry.loops) is not int or not low <= entry.loops <= max_loops:
                raise RegistryError(f"{team}: loops must be {low} to {max_loops}")
            if (entry.status == "unresolved_collision") != (entry.unresolved is not None):
                raise RegistryError(f"{team}: only an unresolved_collision entry carries the flag")
        object.__setattr__(self, "entries", MappingProxyType(dict(sorted(self.entries.items()))))
        object.__setattr__(self, "cache", _frozen_cache(self.cache))

    @classmethod
    def of(cls, theses: Mapping[str, Mapping[str, object]], policy: Policy = POLICY) -> Registry:
        """A registry seating ``theses``."""

        checked = _checked(theses, policy)
        for slot in checked:
            _team(slot)
        return cls({team: Entry(_dump(thesis)) for team, thesis in checked.items()}, policy)

    @property
    def theses(self) -> dict[str, dict]:
        """Fresh copies of every thesis in force: seated and ``unresolved_collision``."""

        return {team: e.thesis for team, e in self.entries.items() if e.status in IN_FORCE}

    @property
    def displaced(self) -> tuple[str, ...]:
        return tuple(team for team, e in self.entries.items() if e.status == "displaced")

    @property
    def unresolved(self) -> tuple[str, ...]:
        return tuple(t for t, e in self.entries.items() if e.status == "unresolved_collision")

    def case(self, registrations: Mapping[str, Mapping[str, object]]) -> ReviewCase:
        """One joint review of ``registrations`` against every thesis in force.
        - A registration identical to the team's thesis in force is no registration.
        - A displaced team is always a candidate: with its new registration, or else with its last
          thesis.
        - A changer's thesis in force enters as its standing slot."""

        fresh = _checked(registrations, self.policy)
        for team in fresh:
            _team(team)
        changed = {}
        for team, thesis in fresh.items():
            entry = self.entries.get(team)
            if entry is not None and entry.status in IN_FORCE:
                if thesis_digest(thesis) == thesis_digest(entry.thesis):
                    continue
            changed[team] = thesis
        for team in self.displaced:
            changed.setdefault(team, self.entries[team].thesis)
        slots = {team: e.thesis for team, e in self.entries.items() if team not in changed}
        slots.update(changed)
        standing = [t for t in changed if t in self.entries and self.entries[t].status in IN_FORCE]
        for team in standing:
            slots[team + STANDING] = self.entries[team].thesis
        return ReviewCase.build(
            slots,
            incumbents=frozenset(self.entries) - frozenset(changed),
            standing=standing,
            loops={t: self.entries[t].loops if t in self.entries else 0 for t in changed},
            policy=self.policy,
            cache=self.cache,
            flagged=self.unresolved,
        )

    def advance(self, case: ReviewCase, resolution: Resolution) -> Registry:
        """The registry after ``resolution`` of ``case``.
        - Incumbents keep their entries.
        - A seated candidate holds its new thesis, with its loops reset.
        - A changer that fell back keeps its old entry, and a directive while it has loops left.
        - A displaced candidate holds a directive while it has loops left. Once they are spent it
          proceeds with its last registered thesis, flagged ``unresolved_collision``.
        - Every pair asked in this step joins the verdict cache."""

        if self.case({team: case.theses[team] for team in case.candidates}) != case:
            raise RegistryError("the case was not built from this registry")
        if resolution.case != case:
            raise RegistryError("the resolution is not this case's")
        outcome = resolution._outcome()
        entries = {team: self.entries[team] for team in case.incumbents}
        bodies = dict(case.slots)
        for team, slot in outcome.seated.items():
            if team not in case.incumbents and slot == team:
                entries[team] = Entry(bodies[team])
        for item in outcome.displaced:
            if item.fallback:
                old = self.entries[item.team]
                loops = old.loops if item.loop is None else item.loop
                entries[item.team] = dataclasses.replace(old, loops=loops)
            elif item.unresolved:
                used = case.loops[item.team]
                flag = Unresolved(item.family, item.reason, item.by, used)
                entries[item.team] = Entry(bodies[item.team], "unresolved_collision", used, flag)
            elif item.loop is not None:
                entries[item.team] = Entry(bodies[item.team], "displaced", item.loop)
            else:
                raise RegistryError(
                    f"{item.team} is displaced with no loop left, yet neither fell back nor is "
                    "flagged: the resolution is inconsistent"
                )
        return Registry(entries, self.policy, resolution.cache_after)

    def replay(
        self,
        payloads: Iterable[Mapping[str, object]],
        *,
        commitment: str,
        frozen: Mapping[str, object] | None = None,
    ) -> Registry:
        """The registry after one round's journaled ``collision_resolved`` payloads, in journal
        order: a restart's rebuild of the entries and the verdict cache.

        **One round at a time.** ``commitment`` is the round's priority commitment, as journaled in
        its ``round_opened`` (``commitment_from_round_opened``). ``frozen`` is the round's
        ``registry_frozen``, when it has one. The rebuild runs:
        - round 1: ``Registry().replay(round_1, commitment=c1, frozen=f1)``;
        - each later round:
          ``Registry.from_payload(f_prev).open_round().replay(round_n, commitment=cn, frozen=fn)``.

        The hash chain is the first line of defence; these checks are the second. Each step is run
        again from its registrations, verdicts, rulings and salt, and is refused when:
        - its commitment is not the round's, or its salt does not match it;
        - a seat's journaled reply, re-parsed under the labels the salt derives, does not give the
          verdicts the step used;
        - its record (the payload without the evidence, verdict cache included) differs from the
          replay's.
        The finished replay must also give ``frozen`` exactly, cache and flags included."""

        if not isinstance(commitment, str) or not _DIGEST.fullmatch(commitment):
            raise RegistryError("replay takes the round's priority commitment from round_opened")
        book = self
        for number, payload in enumerate(payloads, start=1):
            try:
                if payload["commitment"] != commitment:  # type: ignore[index]
                    raise RegistryError("its commitment is not the round's")
                case = book.case(payload["registrations"])  # type: ignore[index,arg-type]
                asked = [r for r in payload["reviews"] if not r["reused"]]  # type: ignore[index,union-attr]

                def verdicts(seat: str, rows: list = asked) -> list[Verdict]:
                    return [
                        Verdict(r["a"], r["b"], r[seat]["collide"], r[seat]["reason"])
                        for r in rows
                        if r[seat] is not None
                    ]

                salt = payload["salt"]  # type: ignore[index]
                _rederive_evidence(payload["reviewers"], asked, salt, verdicts)  # type: ignore[index,arg-type]
                resolution = resolve(
                    deterministic_collisions(
                        case.theses, case.policy, incumbents=case.settled, off_cap=case.off_cap
                    ),
                    verdicts("first"),
                    verdicts("second"),
                    salt,  # type: ignore[arg-type]
                    case=case,
                    commitment=commitment,
                    orchestrator=verdicts("decision"),
                )
                journaled = {k: v for k, v in payload.items() if k != "reviewers"}
                if json.loads(json.dumps(resolution.record())) != json.loads(json.dumps(journaled)):
                    raise RegistryError("its replay differs from its record")
                book = book.advance(case, resolution)
            except (KeyError, TypeError, AttributeError, RegistryError) as error:
                raise RegistryError(
                    f"collision_resolved {number} does not replay: {error}"
                ) from error
        if frozen is not None and json.loads(json.dumps(book.payload())) != json.loads(
            json.dumps(frozen)
        ):
            raise RegistryError("the registry_frozen payload does not re-derive from the round")
        return book

    def open_round(self) -> Registry:
        """The registry at a new round: every loop counter back to 0, flags and the verdict cache
        kept. Refused while a team is mid-loop."""

        if self.displaced:
            raise RegistryError(
                f"{list(self.displaced)} are mid-loop; finish their re-theses first"
            )
        entries = {t: dataclasses.replace(e, loops=0) for t, e in self.entries.items()}
        return Registry(entries, self.policy, self.cache)

    def payload(self) -> dict:
        """The ``registry_frozen`` payload: every team's status, loops, digest, family, flag and
        thesis. A registry freezes only when no team is mid-loop: every team then works from a
        thesis (R-STUCK-THESIS)."""

        if self.displaced:
            raise RegistryError(f"{list(self.displaced)} are mid-loop; a registry freezes after")
        return {
            "theses": {team: entry.as_dict() for team, entry in self.entries.items()},
            "unresolved_collision": list(self.unresolved),
            "verdict_cache": [entry.as_dict() for entry in self.cache.values()],
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, object], policy: Policy = POLICY) -> Registry:
        """The registry a ``registry_frozen`` payload froze; every digest and flag is checked."""

        records = payload.get("theses") if isinstance(payload, Mapping) else None
        if not isinstance(records, Mapping):
            raise RegistryError("a registry_frozen payload holds a 'theses' object")
        entries = {}
        for team, record in records.items():
            if not isinstance(record, Mapping) or not isinstance(record.get("thesis"), Mapping):
                raise RegistryError(f"{team}: a frozen entry holds its thesis")
            if thesis_digest(record["thesis"]) != record.get("thesis_sha256"):
                raise RegistryError(f"{team}: the frozen thesis does not match its digest")
            raw = record.get("unresolved_collision")
            try:
                flag = (
                    None
                    if raw is None
                    else Unresolved(raw["family"], raw["reason"], tuple(raw["by"]), raw["loops"])
                )
                entries[team] = Entry(
                    _dump(record["thesis"]), record["status"], record["loops"], flag
                )
            except (KeyError, TypeError) as error:
                raise RegistryError(f"{team}: a malformed frozen entry ({error})") from error
        registry = cls(entries, policy, cache_from_payload(payload))
        if registry.payload() != json.loads(json.dumps(payload)):
            raise RegistryError("the frozen payload does not rebuild to itself")
        return registry


# --------------------------------------------------------------------------------------------------
# the salt


def commitment_from_round_opened(payload: Mapping[str, object]) -> str:
    """The priority commitment a ``round_opened`` payload records (``ROUND_OPENED_COMMITMENT``)."""

    value = payload.get(ROUND_OPENED_COMMITMENT) if isinstance(payload, Mapping) else None
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise RegistryError(f"the round_opened payload holds no '{ROUND_OPENED_COMMITMENT}' digest")
    return value


def priority_commitment(salt: str) -> str:
    """``sha256(salt)``, the salt as bytes: what ``round_opened`` records before any thesis exists.
    The priority salt is a fresh secret, never the round's own ``salt_hex``, which ``round_opened``
    publishes."""

    return hashlib.sha256(_salt_bytes(salt)).hexdigest()


def priority(salt: str, team: str) -> str:
    """A team's salted priority, ``sha256(salt || team)``; the higher digest wins a pair."""

    return hashlib.sha256(_salt_bytes(salt) + _team(team).encode("ascii")).hexdigest()


def priorities(salt: str, teams: Iterable[str]) -> dict[str, str]:
    return {team: priority(salt, team) for team in sorted(set(teams))}


# --------------------------------------------------------------------------------------------------
# the rule


def thesis_digest(thesis: Mapping[str, object]) -> str:
    """The sha256 of a thesis's canonical JSON. This is the form of the kit's thesis receipt, so the
    digest matches the receipt's ``thesis_sha256``."""

    body = json.dumps(dict(thesis), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def review_digest(thesis: Mapping[str, object]) -> str:
    """The sha256 of the canonical JSON of what a reviewer is shown of ``thesis``: its canonical
    form after the blindness scrub (R-THESIS-CANONICAL). A pair's verdicts are cached under its two
    review digests, so an edit the reviewer cannot see never asks again."""

    body = json.dumps(
        _view(canonical_thesis(thesis)), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def jaccard(a: Collection[str], b: Collection[str]) -> float:
    union = set(a) | set(b)
    return len(set(a) & set(b)) / len(union) if union else 0.0


def deterministic_collisions(
    theses: Mapping[str, Mapping[str, object]],
    policy: Policy = POLICY,
    *,
    incumbents: Collection[str] = (),
    off_cap: Collection[str] = (),
) -> list[Collision]:
    """Every same-family pair of slots, in pair order: ``deterministic`` when the rule makes it
    collide, ``review`` otherwise (R-REVIEW-ALL-SAME-FAMILY); and every pair across families whose
    signal tokens overlap at ``jaccard_collision`` or more, or are identical: ``review``
    (R-CROSS-FAMILY, Task 38).

    ``incumbents`` are the settled slots (``ReviewCase.settled``). Two settled slots are never
    paired: they were judged together before. A team's two slots are never paired either.

    ``off_cap`` are the settled slots of teams flagged ``unresolved_collision``
    (``ReviewCase.off_cap``). They are never paired at all (ruling R-NO-REVIEW-OFF-CAP). Such a team
    sits off the cap and blocks nothing, so no verdict on its pairs could change a seat. Its flag
    clears only through a new thesis, which is a new slot.

    The family cap needs the salted priority and the review's outcome, so ``resolve`` applies it.
    """

    checked = _checked(theses, policy)
    settled = _settled(incumbents, checked)
    flagged = _settled(off_cap, checked)
    if not flagged <= settled:
        raise RegistryError("off-cap slots are settled slots of flagged teams")
    tokens = {slot: _tokens(thesis) for slot, thesis in checked.items()}
    found = []
    for a, b in itertools.combinations(sorted(checked), 2):
        if (a in settled and b in settled) or _team_of(a) == _team_of(b):
            continue
        if a in flagged or b in flagged:  # R-NO-REVIEW-OFF-CAP: moot, never judged
            continue
        first, second = checked[a], checked[b]
        score = jaccard(tokens[a], tokens[b])
        if first["primary_family"] != second["primary_family"]:
            # R-CROSS-FAMILY (Task 38): a relabelled thesis cannot escape the review -- a pair of
            # different families whose signals overlap at the collision Jaccard, or name the very
            # same canonical signal tokens, goes to the reviewers (never the rule's alone)
            if score >= policy.taxonomy.jaccard_collision or tokens[a] == tokens[b]:
                found.append(Collision(a, b, score, "review"))
            continue
        same_direction = first["direction"] == second["direction"]
        same_trade = same_direction and set(first["data_used"]) == set(second["data_used"])
        rule = score >= policy.taxonomy.jaccard_collision or same_trade
        found.append(Collision(a, b, score, "deterministic" if rule else "review"))
    return found


# --------------------------------------------------------------------------------------------------
# the review


def reviewer_input(
    theses: Mapping[str, Mapping[str, object]],
    salt: str,
    *,
    pairs: Iterable[tuple[str, str]] | None = None,
    seat: int = 1,
    policy: Policy = POLICY,
    prompts_dir: Path | None = None,
) -> tuple[str, dict[str, str]]:
    """The reviewer's prompt and its label -> slot map.

    - The text holds ``collision_reviewer.md``, the theses of the slots in ``pairs`` (every pair of
      ``theses`` when None) under labels T1..Tn, and the pairs by label.
    - The labels are shuffled by ``sha256(salt || "\\0reviewer-<seat>\\0" || slot)``. The shuffle is
      deterministic for a salt, different for each seat, and independent of the priority order.
    - Every thesis string is normalised and scrubbed, then checked again. A value that still leaks
      is refused, naming its label and field; the composed text is checked once more.
    """

    checked = _checked(theses, policy)
    salt_bytes = _salt_bytes(salt)
    if seat not in SEATS:
        raise RegistryError(f"a reviewer seat is one of {SEATS}: {seat!r}")
    wanted = _review_pairs(pairs, checked)
    labels = _labels({slot for pair in wanted for slot in pair}, salt_bytes, seat)
    label_of = {slot: label for label, slot in labels.items()}
    teams = {_team_of(slot) for slot in checked}
    taxonomy = "\n".join(f"- {fid}: {label}" for fid, label in policy.taxonomy.families)
    template = (Path(prompts_dir) if prompts_dir is not None else PROMPTS_DIR) / REVIEWER_PROMPT
    try:
        head = render_template(
            template.read_text(encoding="utf-8"),
            {"taxonomy": taxonomy, "reason_max_chars": str(REASON_MAX_CHARS)},
        )
    except (OSError, ValueError) as error:
        raise RegistryError(f"the reviewer prompt cannot be rendered: {error}") from error
    sections = [head.rstrip("\n"), "", "## Theses"]
    for label, slot in labels.items():
        shown_thesis = _view(checked[slot])  # exactly what review_digest hashes
        for field, value in shown_thesis.items():
            for text in _strings(value):
                problem = _blind_problem(text, teams, policy)
                if problem is not None:
                    raise RegistryError(f"{label}'s {field} {problem} after scrubbing; not sent")
        body = json.dumps(shown_thesis, indent=2, ensure_ascii=False)
        sections += ["", f"### {label}", "", "```json", body, "```"]
    listed = sorted(
        (tuple(sorted((label_of[a], label_of[b]), key=_label_number)) for a, b in wanted),
        key=lambda pair: (_label_number(pair[0]), _label_number(pair[1])),
    )
    sections += ["", "## Pairs to judge", ""]
    sections += [f"- {a} and {b}" for a, b in listed]
    sections += ["", "Answer with the JSON array only.", ""]
    text = "\n".join(sections)
    problem = _blind_problem(_clean(text), teams, policy)
    if problem is not None:
        raise RegistryError(f"the reviewer input {problem}; it is not sent")
    return text, labels


def parse_reviewer_verdict(
    text: str,
    labels: Collection[str],
    *,
    pairs: Iterable[tuple[str, str]] | None = None,
) -> list[Verdict]:
    """A reviewer's reply as verdicts over labels.
    - The reply must be one JSON array, alone. One surrounding json code fence is tolerated.
    - Each item is a ``{a, b, collide, reason}`` object over known labels: no self-pair, no pair
      twice in either order, ``collide`` a JSON boolean, and a non-empty reason of at most
      ``REASON_MAX_CHARS``.
    - With ``pairs``, the reply must judge exactly those pairs.
    Anything else, including a reply nested too deep to parse, is a ``RegistryError``."""

    if not isinstance(text, str):
        raise RegistryError(f"a reviewer's reply is text, not {type(text).__name__}")
    known = set(labels)
    body = text.strip()
    fenced = _FENCE.fullmatch(body)
    if fenced is not None:
        body = fenced.group(1)
    try:
        value = _strict_json(body)
    except (ValueError, RecursionError) as error:
        raise RegistryError(
            f"the reply is not exactly one strict JSON value: "
            f"{type(error).__name__}: {error!s:.200}"
        ) from error
    if not isinstance(value, list):
        raise RegistryError(f"the reply must be a JSON array, not {type(value).__name__}")
    verdicts: list[Verdict] = []
    seen: set[frozenset[str]] = set()
    for number, item in enumerate(value, start=1):
        where = f"verdict {number}"
        if not isinstance(item, dict) or set(item) != set(VERDICT_KEYS):
            raise RegistryError(f"{where} must be an object with exactly {', '.join(VERDICT_KEYS)}")
        a, b = item["a"], item["b"]
        for label in (a, b):
            if not isinstance(label, str) or label not in known:
                raise RegistryError(f"{where} names {label!r:.40}, which is not a label here")
        if a == b:
            raise RegistryError(f"{where} pairs {a} with itself")
        key = frozenset((a, b))
        if key in seen:
            raise RegistryError(f"{where} judges {a} and {b} a second time")
        seen.add(key)
        if not isinstance(item["collide"], bool):
            raise RegistryError(f"{where}: collide must be the JSON boolean true or false")
        verdicts.append(Verdict(a, b, item["collide"], _reason(item["reason"], where)))
    if pairs is not None:
        expected = {frozenset(pair) for pair in pairs}
        missing = sorted(sorted(pair) for pair in expected - seen)
        extra = sorted(sorted(pair) for pair in seen - expected)
        if missing or extra:
            raise RegistryError(
                f"the reply must judge exactly the listed pairs: missing {missing}, "
                f"not listed {extra}"
            )
    return verdicts


def run_collision_review(
    theses: Mapping[str, Mapping[str, object]],
    salt: str,
    *,
    review: Callable[[str], str],
    incumbents: Collection[str] = (),
    policy: Policy = POLICY,
    prompts_dir: Path | None = None,
    cache: VerdictCache | None = None,
    off_cap: Collection[str] = (),
) -> ReviewRun:
    """Both reviewers' verdicts on every review pair of ``theses`` that must be asked. No pair, no
    call. For a case, use ``review_case``.

    A pair is asked only when its two thesis digests are not in ``cache`` and no other pair of the
    batch with the same two digests is asked already (R-VERDICT-CACHE): an unchanged pair is
    never sent again.

    Each seat is one call of ``review(prompt) -> reply``. The call gets that seat's own prompt
    (``reviewer_input``, its own label shuffle) and nothing else. No reply, label map or verdict of
    one seat reaches the other, and the second call is made only after the first reply parses. An
    unparseable reply is a ``RegistryError`` naming the seat; the orchestrator runs the review
    again.

    **The production callable** is not built here. Each call must meet this contract:
    - it runs one fresh, headless session of the pinned CLI (``POLICY.agents.cli_version``), on
      ``POLICY.agents.model`` at ``POLICY.agents.organizer_effort``;
    - the session has no tools at all (the theses are in the prompt), no resumed or shared session,
      and no memory or settings of the operator, and it reads the prompt on stdin;
    - it returns the final assistant text verbatim, and raises on a session that fails rather than
      returning partial text;
    - the two calls never share a session, a working directory or a transcript.
    """

    review_pairs = [
        (item.a, item.b)
        for item in deterministic_collisions(theses, policy, incumbents=incumbents, off_cap=off_cap)
        if item.reason == "review"
    ]
    digests = {slot: review_digest(thesis) for slot, thesis in theses.items()}
    pairs = tuple(_asked(review_pairs, digests, _frozen_cache(cache or {})))
    if not pairs:
        return ReviewRun(pairs=(), seats=())
    seats = []
    for seat in SEATS:
        prompt, labels = reviewer_input(
            theses, salt, pairs=pairs, seat=seat, policy=policy, prompts_dir=prompts_dir
        )
        label_of = {slot: label for label, slot in labels.items()}
        reply = review(prompt)
        try:
            judged = parse_reviewer_verdict(
                reply, labels, pairs=[(label_of[a], label_of[b]) for a, b in pairs]
            )
        except RegistryError as error:
            raise ReplyParseError(seat, f"reviewer {seat}: {error}") from error
        verdicts = tuple(
            sorted(
                Verdict(*_pair(labels[item.a], labels[item.b]), item.collide, item.reason)
                for item in judged
            )
        )
        seats.append(SeatRun(seat, prompt, MappingProxyType(dict(labels)), reply, verdicts))
    return ReviewRun(pairs=pairs, seats=tuple(seats))


def review_case(
    case: ReviewCase,
    salt: str,
    *,
    review: Callable[[str], str],
    prompts_dir: Path | None = None,
) -> ReviewRun:
    """``run_collision_review`` of a case: its theses, settled and off-cap slots, policy and
    verdict cache."""

    return run_collision_review(
        case.theses,
        salt,
        review=review,
        incumbents=case.settled,
        policy=case.policy,
        prompts_dir=prompts_dir,
        cache=case.cache,
        off_cap=case.off_cap,
    )


# --------------------------------------------------------------------------------------------------
# the judgement and the resolution


def judge(
    collisions: Iterable[Collision],
    verdicts_a: Iterable[Verdict],
    verdicts_b: Iterable[Verdict],
    *,
    case: ReviewCase,
    orchestrator: Iterable[Verdict] = (),
) -> Judgement:
    """The case's collisions once reviewed, with no salt. The result is the same whatever order the
    inputs come in.

    - ``collisions`` must be ``deterministic_collisions`` of the case.
    - ``verdicts_a`` and ``verdicts_b`` are the two reviewers' verdicts over slots, each judging
      exactly the pairs asked (``review_case``).
    - A review pair that was not asked reuses an earlier verdict on the same two theses, ruling
      included (R-VERDICT-CACHE). That verdict comes from the case's cache or from the pair asked
      in this batch.
    - ``orchestrator`` holds the orchestrator's rulings, one per asked disagreement it decides; it
      may rule on nothing else.
    """

    if not isinstance(case, ReviewCase):
        raise RegistryError("judge takes the ReviewCase the collisions were computed on")
    expected = deterministic_collisions(
        case.theses, case.policy, incumbents=case.settled, off_cap=case.off_cap
    )
    given = list(collisions)
    if any(not isinstance(item, Collision) for item in given) or sorted(
        given, key=_collision_key
    ) != sorted(expected, key=_collision_key):
        raise RegistryError("the collisions are not this case's deterministic_collisions")
    under_review = {(item.a, item.b): item for item in expected if item.reason == "review"}
    digests = case.review_digests
    keys = {pair: _key(digests[pair[0]], digests[pair[1]]) for pair in under_review}
    asked = {pair: under_review[pair] for pair in _asked(under_review, digests, case.cache)}
    reused = set(under_review) - set(asked)
    first = _slot_verdicts(verdicts_a, asked, "the first reviewer", reused=reused)
    second = _slot_verdicts(verdicts_b, asked, "the second reviewer", reused=reused)
    rulings = _slot_verdicts(orchestrator, asked, "the orchestrator", complete=False, reused=reused)
    by_key: dict[tuple[str, str], tuple[Judged, Judged, Judged | None]] = {
        key: (entry.first, entry.second, entry.decision) for key, entry in case.cache.items()
    }
    for pair in asked:
        decision = rulings.get(pair)
        if decision is not None and first[pair].collide == second[pair].collide:
            raise RegistryError(
                f"the reviewers agree on {pair[0]}/{pair[1]}; the orchestrator rules only on a "
                "disagreement"
            )
        by_key[keys[pair]] = (
            Judged(first[pair].collide, first[pair].reason),
            Judged(second[pair].collide, second[pair].reason),
            None if decision is None else Judged(decision.collide, decision.reason),
        )
    reviews = []
    for pair, item in sorted(under_review.items()):
        one, two, ruling = by_key[keys[pair]]
        reviews.append(
            Review(
                pair[0],
                pair[1],
                item.jaccard,
                Verdict(*pair, *one),
                Verdict(*pair, *two),
                None if ruling is None else Verdict(*pair, *ruling),
                reused=pair in reused,
            )
        )
    pairwise = [item for item in expected if item.reason == "deterministic"]
    pairwise += [under_review[(item.a, item.b)] for item in reviews if item.collide is True]
    return Judgement(case, tuple(sorted(pairwise, key=_collision_key)), tuple(reviews))


def resolve(
    collisions: Iterable[Collision],
    verdicts_a: Iterable[Verdict],
    verdicts_b: Iterable[Verdict],
    salt: str,
    *,
    case: ReviewCase,
    commitment: str,
    orchestrator: Iterable[Verdict] = (),
) -> Resolution:
    """``judge`` the case, then seat it with the salt, which must match ``commitment``.

    While a disagreement is undecided, the resolution has no outcome and keeps no salt. Once all are
    decided, seating runs:
    - The incumbents are seated first.
    - The candidates follow, highest priority first, each trying its new thesis and then its
      standing one.
    - A thesis is seated unless it collides with a seated one. Failing that test, it is also refused
      when its family is already full: ``family_cap``, a collision with each of the family's seated
      theses.
    - A candidate whose new thesis fails is displaced. Its directive's taken families are its
      family, every full one and the family of every seated thesis it overlaps (a cross-family
      pair). It holds a directive loop while it has loops left. With its loops spent and no
      fallback, it is ``unresolved``.
    """

    judgement = judge(collisions, verdicts_a, verdicts_b, case=case, orchestrator=orchestrator)
    if not isinstance(commitment, str) or priority_commitment(salt) != commitment:
        raise RegistryError("the salt does not match the commitment recorded at round_opened")
    if not judgement.final:
        return Resolution(judgement, None)
    return Resolution(judgement, _seat(judgement, salt, commitment))


def _seat(judgement: Judgement, salt: str, commitment: str) -> Outcome:
    case = judgement.case
    theses, policy = case.theses, case.policy
    cap, max_loops = policy.taxonomy.max_teams_per_family, policy.budget.max_rethesis_loops
    families = {slot: str(thesis["primary_family"]) for slot, thesis in theses.items()}
    ranks = priorities(salt, {_team_of(slot) for slot in theses})
    colliding = {(item.a, item.b): item for item in judgement.pairwise}

    def by_priority(teams: Iterable[str]) -> tuple[str, ...]:
        return tuple(sorted(set(teams), key=lambda team: (ranks[team], team), reverse=True))

    flagged = case.flagged
    kept = sorted(case.incumbents - flagged)  # seated on the cap: they count, and they block
    off_cap = sorted(case.incumbents & flagged)  # seated flagged teams (R-STUCK-OFF-CAP)
    seated_order = [*kept, *off_cap]
    count = Counter(families[slot] for slot in kept)

    def blockers(slot: str) -> list[str]:
        return [other for other in kept if _pair(slot, other) in colliding]

    def fits(slot: str) -> bool:
        return not blockers(slot) and count[families[slot]] < cap

    cap_collisions, blocked = [], []
    for team in sorted(case.candidates, key=lambda t: (ranks[t], t), reverse=True):
        family = families[team]
        if fits(team):
            kept.append(team)
            seated_order.append(team)
            count[family] += 1
            continue
        hits = blockers(team)
        if hits:
            reasons = {colliding[_pair(team, other)].reason for other in hits}
            reason: Reason = "deterministic" if "deterministic" in reasons else "review"
        else:
            hits = [other for other in kept if families[other] == family]
            for other in hits:
                score = jaccard(_tokens(theses[team]), _tokens(theses[other]))
                cap_collisions.append(Collision(*_pair(team, other), score, "family_cap"))
            reason = "family_cap"
        if team in case.standing and team in flagged:  # a flagged fallback stands, off the cap
            fallback = True
            off_cap.append(team + STANDING)
            seated_order.append(team + STANDING)
        else:
            fallback = team in case.standing and fits(team + STANDING)
            if fallback:
                kept.append(team + STANDING)
                seated_order.append(team + STANDING)
                count[families[team + STANDING]] += 1
        held = {families[other] for other in hits}  # a cross-family overlap holds another one
        blocked.append(
            (team, family, reason, by_priority(_team_of(o) for o in hits), fallback, held)
        )
    full = {family for family, seats in count.items() if seats >= cap}
    displaced = []
    for team, family, reason, by, fallback, held in blocked:
        used = case.loops[team]
        loop = used + 1 if used < max_loops else None
        taken = tuple(
            fid for fid in family_ids(policy) if fid == family or fid in full or fid in held
        )
        unresolved = loop is None and not fallback
        displaced.append(Displacement(team, family, reason, by, taken, fallback, loop, unresolved))
    return Outcome(
        salt=salt,
        commitment=commitment,
        priorities=MappingProxyType(ranks),
        kept=tuple(_team_of(slot) for slot in seated_order),
        seated=MappingProxyType({_team_of(slot): slot for slot in seated_order}),
        displaced=tuple(displaced),
        cap_collisions=tuple(sorted(cap_collisions, key=_collision_key)),
        off_cap=tuple(_team_of(slot) for slot in off_cap),
    )


# --------------------------------------------------------------------------------------------------
# the directive

_DIRECTIVE = (
    "Re-thesis {loop}: the thesis you registered overlaps another registration, so it is not "
    "accepted. Register a new thesis with a different mechanism and different signals. These "
    "families are taken (full, or held by the registration yours overlaps), so a new thesis in one "
    "of them is likely to be refused: {labels}. The re-thesis time is credited."
)
_PREVIOUS_STANDS = " Your previous thesis stays registered until a new one is accepted."
_DIRECTIVE_SHAPE = re.compile(
    r"Re-thesis ([0-9]+): .*? likely to be refused: (.+?)\. The re-thesis time is credited\..*",
    re.DOTALL,
)
_LABEL_SEPARATOR = "; "
# What an official label may never hold: a digit (the directive's only number is the loop), the
# label separator, or a full stop (the end of the label list).
_LABEL_FORBIDDEN = re.compile(r"[0-9]|; |\.")


def directive_text(
    taken_families: Sequence[str],
    loop: int,
    *,
    previous_stands: bool = False,
    policy: Policy = POLICY,
) -> str:
    """The directive for a displaced team.
    - It names the taken families by their LABELS, in taxonomy order, and states the re-thesis loop.
    - It names no team, no signal, no thesis, and no number but the loop. The re-thesis minutes are
      left to the segment prompt's own clock.
    - ``previous_stands`` adds that the team's standing thesis stays in force.
    - A label must be the official ``POLICY.taxonomy`` label of its family, with no digit, no
      separator and no full stop, so nothing from outside the taxonomy reaches a team.
    - The taken families are advice for the team's own family. A new thesis there is reviewed like
      any other, while a full family's cap refuses it outright."""

    if isinstance(loop, bool) or not isinstance(loop, int):
        raise RegistryError(f"the loop is an integer: {loop!r}")
    if not 1 <= loop <= policy.budget.max_rethesis_loops:
        raise RegistryError(
            f"a re-thesis loop is 1 to {policy.budget.max_rethesis_loops}, not {loop}"
        )
    if isinstance(taken_families, str):
        raise RegistryError("taken_families is a sequence of family ids, not one string")
    known = dict(policy.taxonomy.families)
    official = dict(POLICY.taxonomy.families)
    taken = list(taken_families)
    unknown = [family for family in taken if not isinstance(family, str) or family not in known]
    if not taken or unknown or len(set(taken)) != len(taken):
        raise RegistryError(
            f"taken_families must be distinct family ids of the taxonomy, at least one: {taken!r}"
        )
    for fid in taken:
        label = known[fid]
        if official.get(fid) != label or _LABEL_FORBIDDEN.search(label):
            raise RegistryError(
                f"the label of {fid} must be its official taxonomy label, with no digit, '; ' or "
                f"'.': {label!r:.80}"
            )
    labels = _LABEL_SEPARATOR.join(known[fid] for fid in family_ids(policy) if fid in taken)
    text = _DIRECTIVE.format(loop=loop, labels=labels)
    return text + _PREVIOUS_STANDS if previous_stands else text


def directive_prompt_block(text: str, *, policy: Policy = POLICY) -> str:
    """The directive as one line for the next segment's prompt: one item of
    ``runtime.segment_prompt(directives=[...])`` (ruling R-DIRECTIVE-WIRING).

    Only a text ``directive_text`` produces passes. The loop and the labels are read back, the
    directive is rendered again, and anything that differs is refused: a team id, a signal or a
    number slipped into a journaled directive never reaches a team."""

    if not isinstance(text, str):
        raise RegistryError(f"a directive is text, not {type(text).__name__}")
    match = _DIRECTIVE_SHAPE.fullmatch(text)
    by_label = {label: fid for fid, label in policy.taxonomy.families}
    if match is not None:
        labels = match.group(2).split(_LABEL_SEPARATOR)
        if all(label in by_label for label in labels):
            try:
                again = directive_text(
                    [by_label[label] for label in labels],
                    int(match.group(1)),
                    previous_stands=text.endswith(_PREVIOUS_STANDS),
                    policy=policy,
                )
            except RegistryError:
                again = None
            if again == text:
                return text
    raise RegistryError("not a directive that directive_text produced; it is not sent")


# --------------------------------------------------------------------------------------------------
# journal payloads


def registered_payload(team: str, thesis: Mapping[str, object], *, policy: Policy = POLICY) -> dict:
    """The ``thesis_registered`` payload. Its signal tokens are recomputed here, never copied from
    the team's receipt. ``thesis`` is the canonical form the registry keeps, and ``thesis_sha256``
    its digest, the registry key. ``receipt_sha256`` is the digest the kit's receipt carries.
    Under R-ONE-THESIS-PATH the receipt holds the canonical form, so it is computed from the
    canonical form, whatever is passed in: a raw lane file and its receipt give the same value,
    and it always equals ``thesis_sha256``."""

    checked = _checked({_team(team): thesis}, policy)[team]
    return {
        "team": team,
        "thesis_sha256": thesis_digest(checked),
        "receipt_sha256": thesis_digest(checked),
        "primary_family": checked["primary_family"],
        "direction": checked["direction"],
        "data_used": sorted(checked["data_used"]),
        "signal_tokens": sorted(_tokens(checked)),
        "thesis": checked,
    }


def directive_payload(displacement: Displacement, *, policy: Policy = POLICY) -> dict:
    """The ``directive_issued`` payload of a displacement that holds a loop. It holds the text the
    team receives, through ``directive_prompt_block``."""

    if displacement.loop is None:
        raise RegistryError(f"{displacement.team} has no re-thesis loop left: no directive")
    text = directive_text(
        displacement.taken_families,
        displacement.loop,
        previous_stands=displacement.fallback,
        policy=policy,
    )
    return {
        "team": displacement.team,
        "loop": displacement.loop,
        "taken_families": list(displacement.taken_families),
        "previous_stands": displacement.fallback,
        "text": text,
    }


# --------------------------------------------------------------------------------------------------
# helpers


def _team(team: object) -> str:
    if not isinstance(team, str) or not _TEAM_ID.fullmatch(team):
        raise RegistryError(f"a team id is team-NN or canary-NN: {team!r:.40}")
    return team


def _slot(slot: object) -> str:
    if not isinstance(slot, str) or not _SLOT.fullmatch(slot):
        raise RegistryError(f"a slot is a team id, or a team id and {STANDING}: {slot!r:.40}")
    return slot


def _team_of(slot: str) -> str:
    return _SLOT.fullmatch(_slot(slot)).group(1)  # type: ignore[union-attr]


def _pair(a: str, b: str) -> tuple[str, str]:
    _slot(a), _slot(b)
    if _team_of(a) == _team_of(b):
        raise RegistryError(f"a pair is two different teams' slots, not {a} and {b}")
    return (a, b) if a < b else (b, a)


def _key(digest_a: str, digest_b: str) -> tuple[str, str]:
    """A pair's cache key: its two thesis digests, sorted (R-VERDICT-CACHE)."""

    return (digest_a, digest_b) if digest_a <= digest_b else (digest_b, digest_a)


def _asked(
    pairs: Iterable[tuple[str, str]], digests: Mapping[str, str], cache: VerdictCache
) -> list[tuple[str, str]]:
    """The review pairs to ask, in pair order: one per digest key that is not cached."""

    asked, seen = [], set()
    for pair in sorted(pairs):
        key = _key(digests[pair[0]], digests[pair[1]])
        if key not in cache and key not in seen:
            seen.add(key)
            asked.append(pair)
    return asked


def _frozen_cache(cache: object) -> VerdictCache:
    if not isinstance(cache, Mapping):
        raise RegistryError("a verdict cache maps (digest, digest) -> CachedVerdict")
    for key, entry in cache.items():
        if not isinstance(entry, CachedVerdict) or entry.theses != key:
            raise RegistryError("a verdict cache entry is a CachedVerdict under its own key")
    return MappingProxyType(dict(sorted(cache.items())))


def cache_from_payload(payload: Mapping[str, object]) -> VerdictCache:
    """The verdict cache a ``collision_resolved`` or ``registry_frozen`` payload journaled."""

    rows = payload.get("verdict_cache") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise RegistryError("the payload holds no 'verdict_cache' list")
    cache: dict[tuple[str, str], CachedVerdict] = {}
    for row in rows:
        entry = CachedVerdict.from_dict(row)
        if entry.theses in cache:
            raise RegistryError(f"the cache names {entry.theses} twice")
        cache[entry.theses] = entry
    return _frozen_cache(cache)


def _rederive_evidence(
    evidence: list, asked: list, salt: str, verdicts: Callable[[str], list[Verdict]]
) -> None:
    """Re-parse each seat's journaled reply under the labels the salt derives for the asked pairs;
    it must give exactly the verdicts the step used."""

    pairs = [(row["a"], row["b"]) for row in asked]
    if not isinstance(evidence, list) or len(evidence) != (len(SEATS) if pairs else 0):
        raise RegistryError("the reviewers' evidence does not hold one record per seat")
    slots = {slot for pair in pairs for slot in pair}
    for seat, item, column in zip(SEATS, evidence, ("first", "second"), strict=False):
        labels = _labels(slots, _salt_bytes(salt), seat)
        if item.get("seat") != seat or item.get("labels") != labels:
            raise RegistryError(f"seat {seat}'s labels do not re-derive from the salt")
        label_of = {slot: label for label, slot in labels.items()}
        judged = parse_reviewer_verdict(
            item["reply"], labels, pairs=[(label_of[a], label_of[b]) for a, b in pairs]
        )
        again = sorted(
            Verdict(*_pair(labels[v.a], labels[v.b]), v.collide, v.reason) for v in judged
        )
        if again != sorted(verdicts(column)):
            raise RegistryError(f"seat {seat}'s reply does not re-derive its verdicts")


def _collision_key(item: Collision) -> tuple:
    return (item.a, item.b, item.reason, item.jaccard)


def _salt_bytes(salt: object) -> bytes:
    if not isinstance(salt, str) or not _HEX.fullmatch(salt) or len(salt) < 2 * MIN_SALT_BYTES:
        raise RegistryError(
            f"a priority salt is lowercase hex of at least {MIN_SALT_BYTES} whole bytes"
        )
    return bytes.fromhex(salt)


def _view(thesis: Mapping[str, object]) -> dict:
    """What a reviewer is shown of a canonical thesis: its fields in order, scrubbed."""

    return {field: _scrub(thesis[field]) for field in THESIS_FIELDS}


def _labels(slots: Iterable[str], salt: bytes, seat: int) -> dict[str, str]:
    """The seat's label -> slot map: T1..Tn in the order of ``sha256(salt || seat || slot)``."""

    shown = sorted(set(slots), key=lambda slot: (_shuffle_key(salt, seat, slot), slot))
    return {f"T{number}": slot for number, slot in enumerate(shown, start=1)}


def _shuffle_key(salt: bytes, seat: int, slot: str) -> str:
    return hashlib.sha256(salt + f"\0reviewer-{seat}\0".encode("ascii") + slot.encode()).hexdigest()


def _label_number(label: str) -> int:
    match = _LABEL.fullmatch(label)
    return int(match.group(1)) if match is not None else 0


def _dump(thesis: Mapping[str, object]) -> str:
    """The stored form of a thesis: canonical (sorted keys), so a thesis read back from the journal,
    which sorts keys, is the same text."""

    return json.dumps(dict(thesis), sort_keys=True, ensure_ascii=False)


def _tokens(thesis: Mapping[str, object]) -> frozenset[str]:
    try:
        return signal_tokens(thesis)
    except ValueError as error:  # thesis.signal_tokens validates against the default POLICY
        raise RegistryError(f"the thesis's signal tokens: {error}") from error


def _checked(theses: object, policy: Policy) -> dict[str, dict]:
    """Canonical copies of ``theses``, every slot and every thesis checked; all problems at once."""

    if not isinstance(theses, Mapping):
        raise RegistryError("theses are a mapping of team id -> thesis")
    problems, checked = [], {}
    for slot in sorted(theses, key=str):
        _slot(slot)
        canonical, errors = check_thesis(theses[slot], policy)  # the kit's path (R-ONE-THESIS-PATH)
        if canonical is None:
            problems.append(f"{slot}: {'; '.join(errors)}")
        else:
            checked[slot] = canonical
    if problems:
        raise RegistryError("invalid thesis: " + " | ".join(problems))
    return checked


def _settled(incumbents: Collection[str], theses: Mapping[str, object]) -> frozenset[str]:
    if isinstance(incumbents, str):
        raise RegistryError("incumbents are a collection of slots, not one string")
    settled = frozenset(incumbents)
    stray = sorted(settled - set(theses))
    if stray:
        raise RegistryError(f"incumbents without a thesis in the case: {stray}")
    return settled


def _review_pairs(
    pairs: Iterable[tuple[str, str]] | None, theses: Mapping[str, object]
) -> list[tuple[str, str]]:
    if pairs is None:
        wanted = [
            (a, b)
            for a, b in itertools.combinations(sorted(theses), 2)
            if _team_of(a) != _team_of(b)
        ]
    else:
        wanted = []
        for pair in pairs:
            if not isinstance(pair, tuple | list) or len(pair) != 2:
                raise RegistryError(f"a pair is two slots: {pair!r:.60}")
            key = _pair(*pair)
            if key in wanted:
                raise RegistryError(f"the pair {key[0]}/{key[1]} is listed twice")
            if key[0] not in theses or key[1] not in theses:
                raise RegistryError(f"the pair {key[0]}/{key[1]} names a slot without a thesis")
            wanted.append(key)
    if not wanted:
        raise RegistryError("there is no pair to review")
    return sorted(wanted)


def _slot_verdicts(
    verdicts: Iterable[Verdict],
    under_review: Mapping[tuple[str, str], Collision],
    who: str,
    *,
    complete: bool = True,
    reused: Collection[tuple[str, str]] = (),
) -> dict[tuple[str, str], Verdict]:
    found: dict[tuple[str, str], Verdict] = {}
    for item in verdicts:
        if not isinstance(item, tuple) or len(item) != len(VERDICT_KEYS):
            raise RegistryError(f"{who}: a verdict is (a, b, collide, reason)")
        a, b, collide, reason = item
        pair = _pair(a, b)
        if pair in reused:
            raise RegistryError(
                f"{who} judged {pair[0]}/{pair[1]}, whose theses were judged before: its verdict "
                "is reused, never asked again"
            )
        if pair not in under_review:
            raise RegistryError(f"{who} judged {pair[0]}/{pair[1]}, which is not under review")
        if pair in found:
            raise RegistryError(f"{who} judged {pair[0]}/{pair[1]} twice")
        if not isinstance(collide, bool):
            raise RegistryError(f"{who}: collide is a bool")
        found[pair] = Verdict(pair[0], pair[1], collide, _reason(reason, who))
    missing = sorted(set(under_review) - set(found))
    if complete and missing:
        raise RegistryError(f"{who} did not judge {[f'{a}/{b}' for a, b in missing]}")
    return found


def _reason(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > REASON_MAX_CHARS:
        raise RegistryError(
            f"{where}: the reason is a non-empty string of at most {REASON_MAX_CHARS} characters"
        )
    return value


def _json_depth(text: str, limit: int) -> None:
    """Refuse (``ValueError``) JSON nested deeper than ``limit`` arrays and objects, before any
    parser recurses into it; brackets inside strings do not count."""

    depth, in_string, escaped = 0, False, False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > limit:
                raise ValueError(f"the JSON is nested deeper than {limit} levels")
        elif char in "]}":
            depth -= 1


def _strict_json(text: str) -> object:
    """Strict JSON of a reviewer's reply: a duplicate key, a non-finite constant, nesting past
    :data:`MAX_REPLY_DEPTH` and any other parse explosion (``RecursionError`` included) are one
    ``ValueError``, which ``parse_reviewer_verdict`` reports as a ``RegistryError``."""

    def unique(items: list[tuple[str, object]]) -> dict:
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            raise ValueError("a key appears twice")
        return dict(items)

    def constant(name: str) -> object:
        raise ValueError(f"{name} is not JSON")

    _json_depth(text, MAX_REPLY_DEPTH)
    try:
        return json.loads(text, object_pairs_hook=unique, parse_constant=constant)
    except ValueError:
        raise
    except Exception as error:  # a parse explosion: one ValueError
        raise ValueError(f"the JSON does not parse: {type(error).__name__}") from None


def _clean(text: str) -> str:
    """NFKC, with every control, format, private or unassigned character dropped (newlines and
    tabs kept): a fullwidth digit, a zero-width joiner or a no-break space then reads as plain
    text."""

    normal = unicodedata.normalize("NFKC", text)
    return "".join(
        ch for ch in normal if ch in _KEPT_CONTROLS or not unicodedata.category(ch).startswith("C")
    )


def _scrub(value: object) -> object:
    """``value`` cleaned, with every path, long hex run and team mention replaced, recursively."""

    if isinstance(value, str):
        value = _PATH.sub("[path]", _clean(value))
        value = _HEX_RUN.sub("[token]", value)
        return _TEAM_MENTION.sub("[team]", value)
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()}
    return value


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)


def _blind_problem(text: str, teams: Iterable[str], policy: Policy) -> str | None:
    lowered = text.lower()
    if _TEAM_MENTION.search(text) or any(
        team.lower() in lowered for team in (*teams, *policy.teams)
    ):
        return "names a team"
    if _HEX_RUN.search(text):
        return "holds a long hex run (a stage token's shape)"
    if _PATH.search(text):
        return "holds a path"
    return None


__all__ = [
    "IN_FORCE",
    "MAX_REPLY_DEPTH",
    "MIN_SALT_BYTES",
    "REASONS",
    "REASON_MAX_CHARS",
    "ROUND_OPENED_COMMITMENT",
    "REVIEWER_PROMPT",
    "SEATS",
    "STANDING",
    "STATUSES",
    "CachedVerdict",
    "Collision",
    "Displacement",
    "Entry",
    "Judged",
    "Judgement",
    "Outcome",
    "Reason",
    "Registry",
    "RegistryError",
    "ReplyParseError",
    "Resolution",
    "Review",
    "ReviewCase",
    "ReviewRun",
    "SeatRun",
    "Status",
    "Unresolved",
    "Verdict",
    "VerdictCache",
    "cache_from_payload",
    "commitment_from_round_opened",
    "deterministic_collisions",
    "directive_payload",
    "directive_prompt_block",
    "directive_text",
    "jaccard",
    "judge",
    "parse_reviewer_verdict",
    "priorities",
    "priority",
    "priority_commitment",
    "registered_payload",
    "resolve",
    "review_case",
    "review_digest",
    "reviewer_input",
    "run_collision_review",
    "thesis_digest",
]
