"""Task 30: the thesis registry and its collision review (spec §8.2; fix round 1).

Every rule is tested on its real path: the outputs of ``deterministic_collisions``, ``judge``,
``resolve``, ``run_collision_review`` and ``Registry``, never a helper alone. The reviewers are
fakes that read the prompt they are given, the way a no-tool session would. No test launches
``claude``.

The fix round's controller rulings each have tests of their own:
- R-STUCK-THESIS: a team still displaced after the last loop proceeds with its last registered
  thesis, flagged ``unresolved_collision``;
- R-JOINT-REREGISTRATION: one joint batch; priority among changers, never processing order;
  fallback only when the joint result stays clean;
- R-REVIEW-ALL-SAME-FAMILY: every same-family pair that the rule does not decide is reviewed;
- R-VERDICT-CACHE (fix round 2): a pair whose two theses were judged before is never sent again.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import itertools
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import journal, registry, runtime, thesis
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.regimes import LABELS
from crypto_trade.tournament.v8.registry import (
    CachedVerdict,
    Collision,
    Entry,
    Judged,
    Registry,
    RegistryError,
    ReviewCase,
    Unresolved,
    Verdict,
    deterministic_collisions,
    directive_payload,
    directive_prompt_block,
    directive_text,
    judge,
    parse_reviewer_verdict,
    priority_commitment,
    resolve,
    review_case,
    reviewer_input,
    run_collision_review,
)
from crypto_trade.tournament.v8.thesis import (
    DIRECTIONS,
    canonical_thesis,
    signal_tokens,
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_FILE = ROOT / "tournament" / "top40-v8" / "schemas" / "thesis.schema.json"
ROUND_SOURCE = ROOT / "src" / "crypto_trade" / "tournament" / "v8" / "round.py"
SALT = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
OTHER_SALT = "a1" * 16
TEAM_PATTERN = re.compile(r"(?:team|canary)[\W_]{0,6}(?:no\W{0,3})?[0-9]", re.IGNORECASE)
STAGE_TOKEN = "3f9c2a7e0b4d4c1e9a8f6b5d2c1e0f9a"  # the shape of workspace's secrets.token_hex(16)
MAX_LOOPS = POLICY.budget.max_rethesis_loops
_ADDED = " Your previous thesis stays registered until a new one is accepted."


# --------------------------------------------------------------------------------------------------
# fixtures


def sig(*inputs: str, horizon: str = "7d", transform: str = "xs_rank") -> dict:
    return {"inputs": list(inputs), "horizon": horizon, "transform": transform}


def make(
    family: str,
    signals: list[dict],
    *,
    direction: str = "long-short",
    data: tuple[str, ...] = ("bars",),
    mechanism: str = "A mechanism grounded in how crypto flows behave week to week.",
    selection: str = "long the top decile and short the bottom decile of the composite",
    stop: str = "a stop at twice the weekly volatility, clipped to the policy range",
    falsifier: str = "a 1x Sharpe at or below zero in four of the six IS folds",
) -> dict:
    return {
        "primary_family": family,
        "secondary_families": [],
        "direction": direction,
        "mechanism": mechanism,
        "signals": signals,
        "data_used": list(data),
        "selection_rule": selection,
        "stop_logic": stop,
        "regime_expectations": {label: f"what happens in {label}" for label in LABELS},
        "falsifier": falsifier,
    }


DATA_SETS = (("bars",), ("bars", "funding"), ("bars", "benchmark"), ("bars", "open_interest"))


def unique(family: str, n: int) -> dict:
    """A thesis that collides with no other ``unique`` thesis: its own input, and a (direction,
    data) pair of its own for n in 0..15."""

    return make(
        family,
        [sig(f"input_{family.lower()}_{n}")],
        direction=DIRECTIONS[n % 4],
        data=DATA_SETS[n // 4 % 4],
        mechanism=f"Mechanism {family}-{n}: its own idea.",
    )


def copy_of(doc: dict, note: str = "the same idea again") -> dict:
    """The same trade in other words: a deterministic collision with ``doc``."""

    return {**json.loads(json.dumps(doc)), "mechanism": note}


def field() -> dict[str, dict]:
    """A realistic fifteen-team field.
    - F01: a rule collision (Jaccard 2/3), and a third thesis apart from both.
    - F04: a borderline pair (Jaccard exactly 1/4).
    - F08: three theses that share a family without sharing a token."""

    return {
        "team-01": make(
            "F01",
            [
                sig("close", horizon="28d", transform="xs_rank of summed log returns"),
                sig("quote_volume", horizon="7d", transform="liquidity filter"),
            ],
            mechanism="Retail flow chases recent winners; the cross-section of 28-day returns "
            "persists for weeks while funding stays rich on the winners.",
        ),
        "team-02": make(
            "F01",
            [
                sig("close", horizon="4 weeks", transform="XS-Rank of summed log returns"),
                sig("quote_volume", horizon="168h", transform="liquidity filter"),
                sig("funding", horizon="7d", transform="xs_rank"),
            ],
            data=("bars", "funding"),
            mechanism="Momentum in the cross-section, confirmed by funding: crowded winners keep "
            "winning until funding turns.",
        ),
        "team-03": make(
            "F01",
            [sig("close", horizon="90d", transform="time-series momentum sign")],
            direction="long",
            data=("bars", "benchmark"),
            mechanism="Slow absolute momentum: hold the coins whose own quarter is up.",
        ),
        "team-04": make(
            "F03",
            [sig("close", horizon="3d", transform="reversed xs_rank of returns")],
            direction="market-neutral",
            mechanism="Short-horizon overreaction in thin books mean-reverts within days.",
        ),
        "team-05": make(
            "F04",
            [
                sig("funding", horizon="7d", transform="mean"),
                sig("close", horizon="7d", transform="xs_rank"),
                sig("open_interest", horizon="7d", transform="change"),
            ],
            data=("funding", "bars", "open_interest"),
            mechanism="Persistent positive funding pays shorts; crowded longs unwind slowly.",
        ),
        "team-06": make(
            "F04",
            [
                sig("funding", horizon="7d", transform="mean"),
                sig("basis", horizon="1d", transform="z-score"),
            ],
            direction="market-neutral",
            data=("funding", "bars"),
            mechanism="Carry: receive funding where it is richest relative to its own history.",
        ),
        "team-07": make(
            "F05",
            [sig("mark_close", horizon="1d", transform="premium over index")],
            data=("bars", "funding"),
            mechanism="Perp premium over spot mean-reverts as arbitrage capital arrives.",
        ),
        "team-08": make(
            "F06",
            [
                sig("open_interest", horizon="7d", transform="change xs_rank"),
                sig("close", horizon="7d", transform="return sign"),
            ],
            data=("open_interest", "bars"),
            mechanism="Rising open interest into a price move marks new conviction.",
        ),
        "team-09": make(
            "F07",
            [sig("taker_buy_quote_volume", horizon="3d", transform="share of quote volume")],
            mechanism="Aggressive taker buying leads price over the following days.",
        ),
        "team-10": make(
            "F08",
            [sig("close", horizon="30d", transform="realised volatility xs_rank")],
            mechanism="Low-volatility coins earn more per unit of risk than lottery coins.",
        ),
        "team-11": make(
            "F08",
            [sig("high", "low", horizon="14d", transform="parkinson range")],
            direction="long",
            data=("bars", "benchmark"),
            mechanism="Range compression precedes expansion; buy the quietest names.",
        ),
        "team-12": make(
            "F08",
            [sig("funding", horizon="7d", transform="cross-sectional dispersion")],
            direction="market-neutral",
            data=("bars", "funding"),
            mechanism="When funding dispersion is high, risk premia are mispriced.",
        ),
        "team-13": make(
            "F11",
            [sig("close", horizon="1w", transform="hour-of-week mean return")],
            direction="market-neutral",
            mechanism="Weekend liquidity is thin; Monday open re-prices it.",
        ),
        "team-14": make(
            "F12",
            [
                sig("benchmark_close", horizon="60d", transform="trend regime"),
                sig("close", horizon="28d", transform="xs_rank"),
            ],
            data=("bars", "benchmark"),
            mechanism="Momentum only pays in a BTC uptrend; stand aside otherwise.",
        ),
        "team-15": make(
            "F13",
            [
                sig(
                    "close",
                    "funding",
                    "open_interest",
                    "quote_volume",
                    horizon="28d",
                    transform="gradient boosted rank",
                )
            ],
            data=("bars", "funding", "open_interest"),
            mechanism="Many weak signals, combined out of sample, beat any one of them.",
        ),
    }


FIELD_COLLISIONS = [
    ("team-01", "team-02", 2 / 3, "deterministic"),
    ("team-01", "team-03", 0.0, "review"),
    ("team-02", "team-03", 0.0, "review"),
    ("team-05", "team-06", 0.25, "review"),
    ("team-10", "team-11", 0.0, "review"),
    ("team-10", "team-12", 0.0, "review"),
    ("team-11", "team-12", 0.0, "review"),
]


def prio(salt: str, team: str) -> str:
    """The salted priority, computed here without the module."""

    return hashlib.sha256(bytes.fromhex(salt) + team.encode("ascii")).hexdigest()


def ranked(salt: str, teams) -> list[str]:
    return sorted(teams, key=lambda team: prio(salt, team), reverse=True)


_SECTION = re.compile(r"^### (T[0-9]+)\n\n```json\n(.*?)\n```$", re.MULTILINE | re.DOTALL)
_PAIR_LINE = re.compile(r"^- (T[0-9]+) and (T[0-9]+)$", re.MULTILINE)


def prompt_theses(prompt: str) -> dict[str, dict]:
    return {label: json.loads(body) for label, body in _SECTION.findall(prompt)}


class Reviewer:
    """A fake no-tool reviewer: it reads the theses and pairs from the prompt alone and answers
    with ``rule(thesis_a, thesis_b)``, one rule per call in turn."""

    def __init__(self, *rules, fence: bool = False) -> None:
        self.rules = list(rules)
        self.prompts: list[str] = []
        self.replies: list[str] = []
        self.fence = fence

    def __call__(self, prompt: str) -> str:
        rule = self.rules[min(len(self.prompts), len(self.rules) - 1)]
        self.prompts.append(prompt)
        theses = prompt_theses(prompt)
        answer = [
            {"a": a, "b": b, "collide": bool(rule(theses[a], theses[b])), "reason": f"call {n}"}
            for n, (a, b) in enumerate(_PAIR_LINE.findall(prompt), start=1)
        ]
        reply = json.dumps(answer)
        if self.fence:
            reply = f"```json\n{reply}\n```"
        self.replies.append(reply)
        return reply


def always(value: bool):
    return lambda a, b: value


def in_family(fid: str):
    return lambda a, b: a["primary_family"] == fid


def review_and_resolve(
    case: ReviewCase, salt: str = SALT, *, rules=(always(False),), reviewer=None, **kwargs
):
    run = review_case(case, salt, review=reviewer if reviewer is not None else Reviewer(*rules))
    resolution = resolve(
        deterministic_collisions(
            case.theses, case.policy, incumbents=case.settled, off_cap=case.off_cap
        ),
        run.first,
        run.second,
        salt,
        case=case,
        commitment=priority_commitment(salt),
        **kwargs,
    )
    return run, resolution


def step(
    book: Registry,
    registrations: dict,
    salt: str = SALT,
    *,
    rules=(always(False),),
    reviewer=None,
    orchestrator=(),
):
    case = book.case(registrations)
    run, resolution = review_and_resolve(
        case, salt, rules=rules, reviewer=reviewer, orchestrator=orchestrator
    )
    return case, run, resolution, book.advance(case, resolution)


def settle(book: Registry, salt: str = SALT, *, rules=(always(False),)) -> Registry:
    """Run the re-thesis loops with no new registration until no team is mid-loop."""

    for _ in range(MAX_LOOPS + 1):
        if not book.displaced:
            return book
        *_, book = step(book, {}, salt, rules=rules)
    assert not book.displaced
    return book


def jaccard_pair(
    shared: int, only_a: int, only_b: int, *, families: tuple[str, str] = ("F01", "F01")
) -> dict[str, dict]:
    """Two theses (F01 both, or ``families``) whose signal tokens overlap by shared / (shared +
    only_a + only_b), trading different directions on different data so only the Jaccard can make
    the rule fire."""

    common = [f"shared_{n}" for n in range(shared)]
    a = common + [f"left_{n}" for n in range(only_a)]
    b = common + [f"right_{n}" for n in range(only_b)]
    return {
        "team-01": make(families[0], [sig(*a)], direction="long", data=("bars",)),
        "team-02": make(families[1], [sig(*b)], direction="short", data=("bars", "funding")),
    }


def three_in_f08() -> dict[str, dict]:
    theses = field()
    return {team: theses[team] for team in ("team-10", "team-11", "team-12")}


def in_force_invariant(book: Registry) -> None:
    """No family holds more than the cap of seated theses, and no two seated theses collide by the
    rule (a flagged team is the documented exception)."""

    seated = {t: e.thesis for t, e in book.entries.items() if e.status == "seated"}
    counts: dict[str, int] = {}
    for doc in seated.values():
        counts[doc["primary_family"]] = counts.get(doc["primary_family"], 0) + 1
    assert max(counts.values(), default=0) <= POLICY.taxonomy.max_teams_per_family, counts
    rule = [c for c in deterministic_collisions(seated) if c.reason == "deterministic"]
    assert rule == [], rule


# --------------------------------------------------------------------------------------------------
# the schema and the validator


def test_the_committed_schema_is_current() -> None:
    """thesis.schema.json is generated from thesis.py (Task 22); the registry adds no schema."""

    assert SCHEMA_FILE.read_text(encoding="utf-8") == thesis.schema_text()


def test_every_entry_point_refuses_an_invalid_thesis_with_every_error() -> None:
    theses = field()
    theses["team-04"]["direction"] = "sideways"
    theses["team-04"]["data_used"] = []
    theses["team-09"]["primary_family"] = "taker flow"  # a label, not an id
    whole = [
        lambda: deterministic_collisions(theses),
        lambda: reviewer_input(theses, SALT),
        lambda: run_collision_review(theses, SALT, review=Reviewer(always(True))),
        lambda: Registry.of(theses),
        lambda: Registry().case(theses),
        lambda: ReviewCase.build(theses),
    ]
    for call in whole:
        with pytest.raises(RegistryError) as caught:
            call()
        message = str(caught.value)
        for word in ("team-04", "direction", "data_used", "team-09", "primary_family"):
            assert word in message, (word, message)
    with pytest.raises(RegistryError, match="direction"):
        registry.registered_payload("team-04", theses["team-04"])


def test_team_ids_and_slots() -> None:
    good = field()["team-01"]
    for team in ("alpha", "team-1", "TEAM-01", "team-001", "team-01 ", "team-01/other", 7):
        with pytest.raises(RegistryError, match="team id|slot"):
            deterministic_collisions({team: good, "team-02": good})
    assert deterministic_collisions({"canary-03": good, "canary-04": good})  # rehearsal ids
    # a team's own two slots are never paired; its standing slot pairs with other teams
    pair = deterministic_collisions({"team-01": good, "team-01/standing": good, "team-02": good})
    assert [(c.a, c.b) for c in pair] == [("team-01", "team-02"), ("team-01/standing", "team-02")]
    for call in (
        lambda: Registry.of({"team-01/standing": good}),
        lambda: Registry().case({"team-01/standing": good}),
        lambda: registry.registered_payload("team-01/standing", good),
    ):
        with pytest.raises(RegistryError, match="team id"):
            call()


# --------------------------------------------------------------------------------------------------
# the deterministic rule (R-REVIEW-ALL-SAME-FAMILY)


@pytest.mark.parametrize(
    ("shared", "only_a", "only_b", "expected"),
    [
        (1, 0, 0, "deterministic"),  # 1
        (2, 1, 0, "deterministic"),  # 2/3
        (1, 1, 0, "deterministic"),  # 1/2: the collision threshold itself
        (2, 1, 2, "review"),  # 2/5
        (1, 1, 1, "review"),  # 1/3
        (1, 2, 1, "review"),  # 1/4
        (1, 2, 2, "review"),  # 1/5: below the old review floor, reviewed all the same
        (0, 1, 1, "review"),  # 0
    ],
)
def test_jaccard_thresholds(shared: int, only_a: int, only_b: int, expected: str) -> None:
    assert POLICY.taxonomy.jaccard_collision == 0.5
    found = deterministic_collisions(jaccard_pair(shared, only_a, only_b))
    score = shared / (shared + only_a + only_b)
    assert found == [Collision("team-01", "team-02", score, expected)]


def test_every_same_family_pair_is_reviewed_whatever_its_jaccard() -> None:
    assert [
        (c.a, c.b, c.jaccard, c.reason) for c in deterministic_collisions(field())
    ] == FIELD_COLLISIONS
    # a lexical near-copy: "funding|mean|7d" against "funding_rate|average|1 week", Jaccard 0
    near = {
        "team-05": make("F04", [sig("funding", transform="mean")], direction="short"),
        "team-06": make(
            "F04",
            [sig("funding_rate", horizon="1 week", transform="average")],
            direction="market-neutral",
            data=("bars", "funding"),
        ),
    }
    assert deterministic_collisions(near) == [Collision("team-05", "team-06", 0.0, "review")]
    *_, resolution, _ = step(Registry(), near, rules=(always(True),))
    (entry,) = resolution.displaced
    assert entry.reason == "review" and entry.team == ranked(SALT, near)[1]
    *_, apart, _ = step(Registry(), near, rules=(always(False),))
    assert set(apart.kept) == set(near)


def test_the_review_floor_no_longer_gates() -> None:
    """``jaccard_review_floor`` stays in POLICY (its hunk belongs to another task) but no rule
    reads it any more."""

    policy = dataclasses.replace(
        POLICY, taxonomy=dataclasses.replace(POLICY.taxonomy, jaccard_review_floor=0.99)
    )
    assert deterministic_collisions(field(), policy) == deterministic_collisions(field())


def test_the_jaccard_compares_normalised_signal_tokens() -> None:
    theses = field()
    pair = {team: theses[team] for team in ("team-01", "team-02")}
    tokens = {team: signal_tokens(doc) for team, doc in pair.items()}
    # "4 weeks" is 672h, "XS-Rank" is xs_rank, "168h" is 7d: two of three tokens are shared
    assert len(tokens["team-01"] & tokens["team-02"]) == 2
    assert deterministic_collisions(pair) == [
        Collision("team-01", "team-02", 2 / 3, "deterministic")
    ]


def test_same_direction_on_same_data_collides_whatever_the_signals() -> None:
    a = make("F01", [sig("close")], direction="long", data=("bars", "funding"))
    b = make("F01", [sig("open_interest")], direction="long", data=("funding", "bars"))
    assert deterministic_collisions({"team-01": a, "team-02": b}) == [
        Collision("team-01", "team-02", 0.0, "deterministic")
    ]
    for change in ({"direction": "short"}, {"data_used": ["bars"]}):
        assert deterministic_collisions({"team-01": a, "team-02": {**b, **change}}) == [
            Collision("team-01", "team-02", 0.0, "review")
        ], change
    assert deterministic_collisions({"team-01": a, "team-02": {**b, "primary_family": "F02"}}) == []


def test_different_families_meet_only_in_the_review() -> None:
    """R-CROSS-FAMILY (Task 38, adversarial review Finding 4): the family is the team's own label,
    so a pair across families whose signal tokens overlap at ``jaccard_collision`` or more -- or
    are the very same -- goes to the reviewers (never the rule alone); one that overlaps less is
    never paired, the same direction on the same data included."""

    a = make("F01", [sig("close")])
    relabelled = {**a, "primary_family": "F07"}
    assert deterministic_collisions({"team-01": a, "team-02": relabelled}) == [
        Collision("team-01", "team-02", 1.0, "review")
    ]
    assert deterministic_collisions({"team-01": a, "team-02": {**a, "primary_family": "F02"}}) == [
        Collision("team-01", "team-02", 1.0, "review")
    ]
    apart = make("F02", [sig("open_interest")])  # the same direction on the same data
    assert deterministic_collisions({"team-01": a, "team-02": apart}) == []
    at_threshold = jaccard_pair(2, 1, 1, families=("F01", "F02"))  # 2 / 4
    assert POLICY.taxonomy.jaccard_collision == 0.5
    found = deterministic_collisions(at_threshold)
    assert found == [Collision("team-01", "team-02", 0.5, "review")]
    assert deterministic_collisions(jaccard_pair(1, 1, 1, families=("F01", "F02"))) == []  # 1 / 3


def test_a_relabelled_thesis_is_reviewed_and_yields_naming_both_families() -> None:
    """The real step (review, judgement, seating): identical theses under F01 and F07 reach the
    reviewers; a collision displaces the lower priority, whose directive names the family it
    overlaps as taken beside its own; a 'no' seats both. The verdict is cached under the pair's
    review digests (R-VERDICT-CACHE), whatever the families."""

    a = make("F01", [sig("close"), sig("volume", horizon="1d")])
    theses = {"team-01": a, "team-02": {**a, "primary_family": "F07"}}
    *_, resolution, _ = step(Registry(), theses, rules=(always(True),))
    (entry,) = resolution.displaced
    assert entry.reason == "review" and entry.team == ranked(SALT, theses)[1]
    assert entry.taken_families == ("F01", "F07")
    *_, apart, _ = step(Registry(), theses, rules=(always(False),))
    assert set(apart.kept) == set(theses) and not apart.displaced


def test_the_collision_threshold_comes_from_the_policy() -> None:
    policy = dataclasses.replace(
        POLICY, taxonomy=dataclasses.replace(POLICY.taxonomy, jaccard_collision=0.3)
    )
    assert deterministic_collisions(jaccard_pair(1, 1, 1), policy)[0].reason == "deterministic"
    assert deterministic_collisions(jaccard_pair(1, 2, 2), policy)[0].reason == "review"


def test_settled_slots_are_never_paired_again() -> None:
    theses = field()
    found = deterministic_collisions(theses, incumbents={"team-01", "team-02", "team-05"})
    assert [(c.a, c.b) for c in found] == [
        (a, b) for a, b, _, _ in FIELD_COLLISIONS if (a, b) != ("team-01", "team-02")
    ]
    assert deterministic_collisions(theses, incumbents=set(theses)) == []
    with pytest.raises(RegistryError, match="incumbents"):
        deterministic_collisions(theses, incumbents={"team-99"})
    with pytest.raises(RegistryError, match="incumbents"):
        deterministic_collisions(theses, incumbents="team-01")


def test_a_collision_is_well_formed() -> None:
    with pytest.raises(RegistryError, match="in order"):
        Collision("team-02", "team-01", 0.5, "review")
    with pytest.raises(RegistryError, match="two different teams"):
        Collision("team-01", "team-01/standing", 0.5, "review")
    for score in (1.5, -0.1, 1):
        with pytest.raises(RegistryError, match="Jaccard"):
            Collision("team-01", "team-02", score, "review")  # type: ignore[arg-type]
    with pytest.raises(RegistryError, match="reason"):
        Collision("team-01", "team-02", 0.5, "near")  # type: ignore[arg-type]
    assert registry.REASONS == ("deterministic", "review", "family_cap")


# --------------------------------------------------------------------------------------------------
# the salted priority


def test_priority_and_commitment_are_plain_sha256() -> None:
    assert registry.priority(SALT, "team-07") == prio(SALT, "team-07")
    assert priority_commitment(SALT) == hashlib.sha256(bytes.fromhex(SALT)).hexdigest()
    assert registry.priorities(SALT, ["team-02", "team-01"]) == {
        "team-01": prio(SALT, "team-01"),
        "team-02": prio(SALT, "team-02"),
    }


@pytest.mark.parametrize(
    "salt", ["", "ab" * 15, "AB" * 16, "abc" * 11, "zz" * 16, "ab" * 16 + "a", b"ab" * 16, None]
)
def test_a_priority_salt_is_lowercase_hex_of_sixteen_bytes(salt) -> None:
    with pytest.raises(RegistryError, match="salt"):
        priority_commitment(salt)


def test_min_salt_bytes_matches_the_round_runner() -> None:
    match = re.search(r"^MIN_SALT_BYTES = ([0-9]+)$", ROUND_SOURCE.read_text(), re.MULTILINE)
    assert match is not None and int(match.group(1)) == registry.MIN_SALT_BYTES


def test_the_salt_must_match_its_commitment() -> None:
    case = Registry().case(field())
    run = run_collision_review(case.theses, SALT, review=Reviewer(always(True)))
    collisions = deterministic_collisions(case.theses)
    for commitment in (priority_commitment(OTHER_SALT), "", SALT, None):
        with pytest.raises(RegistryError, match="commitment"):
            resolve(collisions, run.first, run.second, SALT, case=case, commitment=commitment)


def test_the_winner_of_a_colliding_pair_is_the_higher_priority() -> None:
    theses = {team: field()[team] for team in ("team-01", "team-02")}
    winners = set()
    for n in range(12):
        salt = f"{n:02x}" * 16
        *_, resolution, _ = step(Registry(), theses, salt)
        high, low = ranked(salt, theses)
        assert resolution.kept == (high,)
        assert [entry.team for entry in resolution.displaced] == [low]
        assert resolution.displaced[0].by == (high,)
        assert resolution.displaced[0].reason == "deterministic"
        winners.add(high)
    assert winners == {"team-01", "team-02"}  # the salt decides, not the team id


def test_the_resolution_is_the_same_whatever_order_the_inputs_arrive_in() -> None:
    theses = field()
    case = Registry().case(theses)
    run = run_collision_review(case.theses, SALT, review=Reviewer(always(True), always(False)))
    collisions = deterministic_collisions(case.theses)
    rulings = [Verdict(a, b, n % 2 == 0, "ruled") for n, (a, b) in enumerate(run.pairs)]
    reference = resolve(
        collisions,
        run.first,
        run.second,
        SALT,
        case=case,
        commitment=priority_commitment(SALT),
        orchestrator=rulings,
    )
    assert reference.final
    for turn in range(4):
        order = ranked(f"{turn:02x}" * 16, theses)
        again_case = Registry().case({team: theses[team] for team in order})
        assert again_case == case
        again = resolve(
            list(reversed(collisions)) if turn % 2 else collisions,
            [Verdict(v.b, v.a, v.collide, v.reason) for v in reversed(run.first)],
            list(reversed(run.second)),
            SALT,
            case=again_case,
            commitment=priority_commitment(SALT),
            orchestrator=[Verdict(v.b, v.a, v.collide, v.reason) for v in reversed(rulings)],
        )
        assert again == reference
        assert again.payload(run) == reference.payload(run)


def test_judging_needs_no_salt_and_an_undecided_resolution_reveals_nothing() -> None:
    """M7: the orchestrator rules on a split pair before any priority exists."""

    assert "salt" not in inspect.signature(judge).parameters
    theses = {team: field()[team] for team in ("team-05", "team-06")}
    case = Registry().case(theses)
    run = run_collision_review(case.theses, SALT, review=Reviewer(always(True), always(False)))
    collisions = deterministic_collisions(case.theses)
    judgement = judge(collisions, run.first, run.second, case=case)
    assert [(r.a, r.b) for r in judgement.disagreements] == [("team-05", "team-06")]
    assert not judgement.final
    resolution = resolve(
        collisions, run.first, run.second, SALT, case=case, commitment=priority_commitment(SALT)
    )
    assert resolution.outcome is None and SALT not in repr(resolution)
    for name in ("priorities", "order", "reveal", "kept", "seated", "displaced", "unresolved"):
        with pytest.raises(RegistryError, match="orchestrator must rule"):
            getattr(resolution, name)
    ruled = [Verdict("team-05", "team-06", True, "the orchestrator read both")]
    assert judge(collisions, run.first, run.second, case=case, orchestrator=ruled).final
    decided = resolve(
        collisions,
        run.first,
        run.second,
        SALT,
        case=case,
        commitment=priority_commitment(SALT),
        orchestrator=ruled,
    )
    assert decided.reveal["salt"] == SALT


# --------------------------------------------------------------------------------------------------
# the family cap


def test_the_family_cap_seats_the_two_highest_priorities() -> None:
    first, second, third = ranked(SALT, ["team-10", "team-11", "team-12"])
    # the excess shares one of three tokens with the first holder: a nonzero cap Jaccard
    theses = {
        first: make("F08", [sig("close", horizon="30d", transform="realised volatility")]),
        second: make("F08", [sig("high", "low", horizon="14d")], direction="long"),
        third: make(
            "F08",
            [sig("close", "open", "volume", horizon="30d", transform="realised volatility")],
            direction="market-neutral",
            data=("bars", "funding"),
        ),
    }
    assert POLICY.taxonomy.max_teams_per_family == 2
    assert {c.reason for c in deterministic_collisions(theses)} == {"review"}
    run, resolution, _ = step(Registry(), theses)[1:]
    assert resolution.kept == (first, second)
    (entry,) = resolution.displaced
    assert (entry.team, entry.family, entry.reason, entry.by) == (
        third,
        "F08",
        "family_cap",
        (first, second),
    )
    assert entry.taken_families == ("F08",)
    caps = {(c.a, c.b): c.jaccard for c in resolution.collisions if c.reason == "family_cap"}
    assert caps == {
        tuple(sorted((third, first))): 1 / 3,
        tuple(sorted((third, second))): 0.0,
    }
    assert {item["reason"] for item in resolution.payload(run)["collisions"]} == {"family_cap"}


def test_the_cap_names_only_the_seated_holders() -> None:
    """Four F08 theses, none colliding: the third and fourth yield to the two seated teams only,
    never to each other."""

    theses = {
        **three_in_f08(),
        "team-13": make(
            "F08", [sig("open_interest", horizon="1d", transform="jump count")], direction="short"
        ),
    }
    *_, resolution, _ = step(Registry(), theses)
    first, second, third, fourth = ranked(SALT, theses)
    assert resolution.kept == (first, second)
    assert [(entry.team, entry.reason, entry.by) for entry in resolution.displaced] == [
        (third, "family_cap", (first, second)),
        (fourth, "family_cap", (first, second)),
    ]
    assert {(c.a, c.b) for c in resolution.collisions} == {
        tuple(sorted((low, high))) for low in (third, fourth) for high in (first, second)
    }


@pytest.mark.parametrize(("cap", "seated"), [(1, 1), (2, 2), (3, 3)])
def test_the_family_cap_comes_from_the_registry_policy(cap: int, seated: int) -> None:
    policy = dataclasses.replace(
        POLICY, taxonomy=dataclasses.replace(POLICY.taxonomy, max_teams_per_family=cap)
    )
    book = Registry(policy=policy)
    case, _, resolution, _ = step(book, three_in_f08())
    assert case.policy is policy
    assert resolution.kept == tuple(ranked(SALT, three_in_f08())[:seated])
    assert len(resolution.displaced) == 3 - seated


def test_the_cap_counts_seated_teams_only() -> None:
    """The family's other two theses collide: the loser is displaced by the collision, and the
    third team fits under the cap."""

    a, b, c = ranked(SALT, ["team-01", "team-02", "team-03"])
    same = make("F08", [sig("close", transform="realised volatility")], direction="long")
    theses = {a: same, b: copy_of(same), c: three_in_f08()["team-12"]}
    *_, resolution, _ = step(Registry(), theses)
    assert resolution.kept == (a, c)
    assert [(entry.team, entry.reason) for entry in resolution.displaced] == [(b, "deterministic")]


def test_a_displaced_team_blocks_no_one() -> None:
    """a > b > c; a-b and b-c collide by the rule, while the reviewers clear a-c: b yields to a, and
    c keeps its thesis because b no longer holds one."""

    a, b, c = ranked(SALT, ["team-04", "team-05", "team-06"])
    theses = {
        a: make("F02", [sig("x1", "x2")], direction="long", data=("bars",)),
        b: make("F02", [sig("x1", "x2", "x3", "x4")], direction="short", data=("funding",)),
        c: make("F02", [sig("x3", "x4")], direction="market-neutral", data=("benchmark",)),
    }
    assert {(i.a, i.b, i.reason) for i in deterministic_collisions(theses)} == {
        (*sorted((a, b)), "deterministic"),
        (*sorted((b, c)), "deterministic"),
        (*sorted((a, c)), "review"),
    }
    *_, resolution, _ = step(Registry(), theses)
    assert resolution.kept == (a, c)
    assert [entry.team for entry in resolution.displaced] == [b]


def test_incumbents_are_never_displaced() -> None:
    theses = three_in_f08()
    top, mid, low = ranked(SALT, theses)
    book = Registry.of({mid: theses[mid], low: theses[low]})
    *_, resolution, after = step(book, {top: theses[top]})
    assert resolution.kept == tuple(sorted((mid, low)))
    assert [(entry.team, entry.reason) for entry in resolution.displaced] == [(top, "family_cap")]
    *_, resolution, _ = step(book, {top: copy_of(theses[low], "a copy of a seated thesis")})
    assert [(entry.team, entry.reason, entry.by) for entry in resolution.displaced] == [
        (top, "deterministic", (low,))
    ]


# --------------------------------------------------------------------------------------------------
# the reviewer input


def test_the_reviewer_input_shuffles_labels_by_salt_and_seat() -> None:
    theses = field()
    text, labels = reviewer_input(theses, SALT)
    assert list(labels) == [f"T{n}" for n in range(1, 16)]
    assert sorted(labels.values()) == sorted(theses)
    assert reviewer_input(theses, SALT) == (text, labels)  # deterministic for a salt
    seat_two = reviewer_input(theses, SALT, seat=2)[1]
    other = reviewer_input(theses, OTHER_SALT)[1]
    assert seat_two != labels and other != labels and sorted(other.values()) == sorted(theses)
    assert list(labels.values()) != ranked(SALT, theses)  # not the priority order
    for label, team in labels.items():  # the label shows that team's thesis
        assert prompt_theses(text)[label]["mechanism"] == theses[team]["mechanism"]
    with pytest.raises(RegistryError, match="seat"):
        reviewer_input(theses, SALT, seat=3)


PLANTED = (
    "team-03",
    "Team_11",
    "Team\u00a003",  # a no-break space: NFKC makes it a space
    "team-\uff10\uff13",  # fullwidth digits: NFKC makes them ASCII
    "team #3",
    "team no. 3",
    "Team 3",
    "canary-02",
    "(team-07)",
)
REFUSED_SPELLINGS = (
    "team\u201003",  # a Unicode hyphen: not ASCII after NFKC
    "team\u200b-03",  # a zero-width space
    "te\u200bam-07",  # a zero-width space inside the word
    "tea\u00adm-05",  # a soft hyphen inside the word
)
PATHS = (
    f"/home/roberto/.top40v8-stage/{STAGE_TOKEN}/lane/research/notes.md",
    "~/notes/funding.md",
    "$HOME/.top40v8-stage/lane/x.md",
    "${STAGE}/lane/y.md",
    "file:///work/lane/x.md",
    "//srv/stage/lane",
    "/work/lane/strategy/rank.py",
    "C:\\Users\\stage\\x.md",
)


def test_the_reviewer_input_names_no_team_token_or_path() -> None:
    theses = field()
    theses["team-05"]["mechanism"] = (
        "Funding persists. Unlike "
        + ", ".join(PLANTED)
        + f"; see {' and '.join(PATHS[:4])}; run {STAGE_TOKEN}."
    )
    theses["team-06"]["signals"][0]["inputs"] = ["funding", "team-12 funding"]
    theses["team-06"]["selection_rule"] = "the long/short legs from " + " or ".join(PATHS[4:])
    pairs = [("team-05", "team-06"), ("team-01", "team-02")]
    text, labels = reviewer_input(theses, SALT, pairs=pairs)
    assert sorted(labels.values()) == ["team-01", "team-02", "team-05", "team-06"]
    plain = unicodedata.normalize("NFKC", text)
    plain = "".join(ch for ch in plain if unicodedata.category(ch) != "Cf")
    assert not TEAM_PATTERN.search(plain), TEAM_PATTERN.search(plain)
    assert not any(team in plain.lower() for team in POLICY.teams)
    assert not re.search(r"[0-9a-fA-F]{32}", plain)
    for path in PATHS:
        assert path not in text, path
    for fragment in ("/home", "/work", "~/", "$HOME", "${", "file:", "//srv", "C:\\"):
        assert fragment not in plain, fragment
    assert "[team]" in text and "[token]" in text and "[path]" in text
    assert "Funding persists" in text and "the long/short legs" in text  # the content stays
    assert theses["team-09"]["mechanism"] not in text  # a thesis in no pair is not shown
    shown = prompt_theses(text)
    assert all(list(item) == list(thesis.THESIS_FIELDS) for item in shown.values())
    label_of = {team: label for label, team in labels.items()}
    assert _PAIR_LINE.findall(text) == sorted(
        [tuple(sorted((label_of[a], label_of[b]), key=lambda x: int(x[1:]))) for a, b in pairs],
        key=lambda pair: (int(pair[0][1:]), int(pair[1][1:])),
    )


def test_no_escape_can_join_a_hex_run() -> None:
    """M2 under R-THESIS-ASCII: a thesis is ASCII after NFKC, so the rendered JSON holds no
    escape that could join digits into a 32-hex run. The en-dash itself is refused."""

    theses = {team: field()[team] for team in ("team-05", "team-06")}
    run_of_28 = "0123456789abcdef0123456789ab"
    theses["team-05"]["mechanism"] = f"Funding over 7 days\u2013{run_of_28} persists."
    with pytest.raises(RegistryError, match="U\\+2013"):
        reviewer_input(theses, SALT)
    theses["team-05"]["mechanism"] = f"Funding over 7 days-{run_of_28} persists."
    text, _ = reviewer_input(theses, SALT)
    assert f"7 days-{run_of_28}" in text and "\\u" not in text


def test_spellings_that_are_not_ascii_are_refused_before_any_review() -> None:
    for spelling in REFUSED_SPELLINGS:
        theses = pair_0506()
        theses["team-05"]["mechanism"] = f"Funding persists, unlike {spelling}."
        with pytest.raises(RegistryError, match="printable ASCII"):
            reviewer_input(theses, SALT)


def test_a_value_that_still_leaks_is_refused_by_label_and_field(monkeypatch) -> None:
    """M2: each scrubbed value is checked on its own, so a scrub that misses names the thesis and
    field instead of blocking the review blindly."""

    theses = {team: field()[team] for team in ("team-05", "team-06")}
    theses["team-06"]["stop_logic"] = "as team-03 does"
    monkeypatch.setattr(registry, "_scrub", lambda value: value)
    with pytest.raises(RegistryError, match=r"T[12]'s stop_logic names a team"):
        reviewer_input(theses, SALT)


@pytest.mark.parametrize(
    "leak",
    [
        "Ask team-04 first.",
        "Ask team-\uff10\uff14 first.",
        "Ask te\u200bam-04 first.",
        "Files live in /srv/stage/lane.",
        f"Token {STAGE_TOKEN}.",
        "{{nope}}",
    ],
)
def test_a_reviewer_template_that_leaks_is_never_sent(tmp_path: Path, leak: str) -> None:
    template = (runtime.PROMPTS_DIR / registry.REVIEWER_PROMPT).read_text(encoding="utf-8")
    (tmp_path / registry.REVIEWER_PROMPT).write_text(template + "\n" + leak + "\n")
    with pytest.raises(RegistryError, match="not sent|rendered"):
        reviewer_input(field(), SALT, prompts_dir=tmp_path)
    (tmp_path / registry.REVIEWER_PROMPT).write_text(template)
    assert reviewer_input(field(), SALT, prompts_dir=tmp_path)


def test_the_reviewer_prompt_states_the_contract_neutrally() -> None:
    raw = (runtime.PROMPTS_DIR / registry.REVIEWER_PROMPT).read_text(encoding="utf-8")
    assert "{{taxonomy}}" in raw and "{{reason_max_chars}}" in raw
    assert "look close" not in raw and "share a" in raw  # every same-family pair is reviewed (M6)
    assert '"collide": true' not in raw and '"collide": false' not in raw  # no anchoring example
    text, _ = reviewer_input(field(), SALT, pairs=[("team-05", "team-06")])
    assert "{{" not in text and "}}" not in text
    assert "You have no tools" in text and "one JSON array and nothing else" in text
    assert '"a"' in text and '"collide"' in text and '"reason"' in text
    assert f"at most {registry.REASON_MAX_CHARS} characters" in text
    for fid, label in POLICY.taxonomy.families:
        assert f"- {fid}: {label}" in text
    assert text.rstrip().endswith("Answer with the JSON array only.")


# --------------------------------------------------------------------------------------------------
# the reviewer's reply

LABELS3 = ("T1", "T2", "T3")
GOOD = [{"a": "T1", "b": "T2", "collide": True, "reason": "same trade"}]


def test_a_strict_reply_parses() -> None:
    reply = json.dumps(GOOD + [{"a": "T3", "b": "T1", "collide": False, "reason": "apart"}])
    expected = [Verdict("T1", "T2", True, "same trade"), Verdict("T3", "T1", False, "apart")]
    assert parse_reviewer_verdict(reply, LABELS3) == expected
    assert parse_reviewer_verdict(f"```json\n{reply}\n```", LABELS3) == expected
    assert parse_reviewer_verdict(f"  \n{reply}\n\n", LABELS3) == expected
    assert parse_reviewer_verdict(reply, LABELS3, pairs=[("T2", "T1"), ("T1", "T3")]) == expected
    assert parse_reviewer_verdict("[]", LABELS3) == []
    longest = "x" * registry.REASON_MAX_CHARS  # exactly at the bound (M10)
    assert parse_reviewer_verdict(json.dumps([{**GOOD[0], "reason": longest}]), LABELS3)


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "no",
        "Here is my verdict: " + json.dumps(GOOD),
        json.dumps(GOOD) + "\nThat is all.",
        json.dumps(GOOD) + json.dumps(GOOD),
        "```\n" + json.dumps(GOOD) + "\n```",  # only a json fence is tolerated
        "```json\n" + json.dumps(GOOD) + "\n```\n```json\n[]\n```",
        "```json\n```json\n" + json.dumps(GOOD) + "\n```\n```",
        json.dumps(GOOD[0]),  # an object, not an array
        json.dumps({"verdicts": GOOD}),
        json.dumps([{**GOOD[0], "a": "T4"}]),  # an unknown label
        json.dumps([{**GOOD[0], "a": "team-01"}]),
        json.dumps([{**GOOD[0], "b": "T1"}]),  # a self-pair
        json.dumps(GOOD + [{**GOOD[0], "a": "T2", "b": "T1"}]),  # the same pair twice
        json.dumps(GOOD + GOOD),
        json.dumps([{**GOOD[0], "collide": "true"}]),
        json.dumps([{**GOOD[0], "collide": 1}]),
        json.dumps([{**GOOD[0], "collide": None}]),
        json.dumps([{**GOOD[0], "reason": ""}]),
        json.dumps([{**GOOD[0], "reason": "   "}]),
        json.dumps([{**GOOD[0], "reason": "x" * (registry.REASON_MAX_CHARS + 1)}]),
        json.dumps([{**GOOD[0], "reason": 3}]),
        json.dumps([{**GOOD[0], "confidence": 0.9}]),  # an extra key
        json.dumps([{key: GOOD[0][key] for key in ("a", "b", "collide")}]),  # a missing key
        '[{"a": "T1", "a": "T3", "b": "T2", "collide": true, "reason": "r"}]',  # a key twice
        '[{"a": "T1", "b": "T2", "collide": true, "reason": "r", "score": NaN}]',
        "[" * 100_000 + "]" * 100_000,  # too deep to parse (M3)
        "[1, 2]",
        None,
    ],
)
def test_any_other_reply_is_refused(reply) -> None:
    with pytest.raises(RegistryError):
        parse_reviewer_verdict(reply, LABELS3)


def test_a_reply_must_judge_exactly_the_listed_pairs() -> None:
    reply = json.dumps(GOOD)
    with pytest.raises(RegistryError, match="missing"):
        parse_reviewer_verdict(reply, LABELS3, pairs=[("T1", "T2"), ("T2", "T3")])
    with pytest.raises(RegistryError, match="not listed"):
        parse_reviewer_verdict(reply, LABELS3, pairs=[("T2", "T3")])


# --------------------------------------------------------------------------------------------------
# launching the two reviewers


def test_two_independent_reviewer_calls_judge_the_review_pairs() -> None:
    theses = field()
    rule_one = lambda a, b: a["direction"] == b["direction"]  # noqa: E731
    rule_two = lambda a, b: sorted(a["data_used"]) != sorted(b["data_used"])  # noqa: E731
    reviewer = Reviewer(rule_one, rule_two)
    run = run_collision_review(theses, SALT, review=reviewer)
    assert run.pairs == tuple((a, b) for a, b, _, reason in FIELD_COLLISIONS if reason == "review")
    assert len(reviewer.prompts) == 2
    for seat, prompt in zip(registry.SEATS, reviewer.prompts, strict=True):
        expected, labels = reviewer_input(theses, SALT, pairs=run.pairs, seat=seat)
        assert prompt == expected and dict(run.seats[seat - 1].labels) == labels
    assert reviewer.replies[0] not in reviewer.prompts[1]  # nothing of one seat reaches the other
    for verdicts, rule in ((run.first, rule_one), (run.second, rule_two)):
        assert {(v.a, v.b): v.collide for v in verdicts} == {
            (a, b): rule(theses[a], theses[b]) for a, b in run.pairs
        }
    evidence = run.evidence()
    assert [item["seat"] for item in evidence] == [1, 2]
    assert evidence[0]["reply"] == reviewer.replies[0]
    assert evidence[1]["prompt_sha256"] == hashlib.sha256(reviewer.prompts[1].encode()).hexdigest()


def test_the_seats_see_different_shuffles() -> None:
    theses = field()
    pairs = [(a, b) for a, b in itertools.combinations(sorted(theses), 2)][:20]
    first = reviewer_input(theses, SALT, pairs=pairs, seat=1)[1]
    second = reviewer_input(theses, SALT, pairs=pairs, seat=2)[1]
    assert sorted(first.values()) == sorted(second.values()) and first != second


def test_no_review_pair_means_no_reviewer_call() -> None:
    theses = {team: field()[team] for team in ("team-01", "team-02", "team-04", "team-07")}
    reviewer = Reviewer(always(True))
    run = run_collision_review(theses, SALT, review=reviewer)
    assert reviewer.prompts == [] and run.pairs == () and run.seats == ()
    assert run.first == () and run.second == () and run.evidence() == []


def test_settled_pairs_never_reach_the_reviewers() -> None:
    """M4: the incumbents passed to the review keep their own pair out of it."""

    theses = three_in_f08()
    case = Registry.of({t: theses[t] for t in ("team-10", "team-11")}).case(
        {"team-12": theses["team-12"]}
    )
    assert case.settled == {"team-10", "team-11"}
    reviewer = Reviewer(always(False))
    run = run_collision_review(case.theses, SALT, review=reviewer, incumbents=case.settled)
    assert run.pairs == (("team-10", "team-12"), ("team-11", "team-12"))
    assert all(len(_PAIR_LINE.findall(prompt)) == 2 for prompt in reviewer.prompts)
    assert len(run_collision_review(case.theses, SALT, review=Reviewer(always(False))).pairs) == 3


@pytest.mark.parametrize("bad_seat", [1, 2])
def test_an_unparseable_reply_stops_the_review(bad_seat: int) -> None:
    calls: list[str] = []
    good = Reviewer(always(True))

    def review(prompt: str) -> str:
        calls.append(prompt)
        return "I think they collide." if len(calls) == bad_seat else good(prompt)

    with pytest.raises(RegistryError, match=f"reviewer {bad_seat}"):
        run_collision_review(field(), SALT, review=review)
    assert len(calls) == bad_seat  # the second reviewer is not asked after the first fails


def test_a_reply_too_deep_to_parse_is_a_registry_error_of_its_seat() -> None:
    # refused before any parser recurses (Task 29b fix round 2): nesting past MAX_REPLY_DEPTH
    with pytest.raises(RegistryError, match="reviewer 1: .*nested deeper than 64"):
        run_collision_review(field(), SALT, review=lambda prompt: "[" * 100_000 + "]" * 100_000)


def test_a_reply_that_is_not_text_is_refused() -> None:
    with pytest.raises(RegistryError, match="reviewer 1"):
        run_collision_review(field(), SALT, review=lambda prompt: None)  # type: ignore[arg-type,return-value]


# --------------------------------------------------------------------------------------------------
# judging and resolving


def pair_0506() -> dict[str, dict]:
    return {team: field()[team] for team in ("team-05", "team-06")}


def test_agreeing_reviewers_decide_the_pair() -> None:
    *_, collide, _ = step(Registry(), pair_0506(), rules=(always(True),))
    loser = ranked(SALT, pair_0506())[1]
    assert collide.final and collide.disagreements == ()
    assert [entry.team for entry in collide.displaced] == [loser]
    assert collide.displacement(loser).reason == "review"
    assert collide.reviews[0].decided_by == "reviewers" and collide.reviews[0].collide is True
    *_, apart, _ = step(Registry(), pair_0506(), rules=(always(False),))
    assert set(apart.kept) == set(pair_0506()) and apart.displaced == ()


def test_a_disagreement_is_flagged_and_nothing_is_decided() -> None:
    case = Registry().case(field())
    run, resolution = review_and_resolve(case, rules=(always(True), always(False)))
    assert len(resolution.disagreements) == 6
    flagged = resolution.disagreements[0]
    assert flagged.first.collide is True and flagged.second.collide is False
    assert flagged.collide is None and flagged.decided_by is None
    assert resolution.undecided == resolution.disagreements and not resolution.final
    for attempt in (
        lambda: resolution.kept,
        lambda: resolution.displaced,
        lambda: resolution.payload(run),
        lambda: resolution.displacement("team-02"),
        lambda: resolution.directive_payloads(),
        lambda: Registry().advance(case, resolution),
    ):
        with pytest.raises(RegistryError, match="orchestrator must rule"):
            attempt()


@pytest.mark.parametrize("ruling", [True, False])
def test_the_orchestrator_decides_a_disagreement(ruling: bool) -> None:
    case = Registry().case(pair_0506())
    decision = Verdict("team-06", "team-05", ruling, "the orchestrator read both")
    run, resolution = review_and_resolve(
        case, rules=(always(False), always(True)), orchestrator=[decision]
    )
    assert resolution.final
    (flagged,) = resolution.disagreements  # still shown after the ruling
    assert flagged.decided_by == "orchestrator" and flagged.collide is ruling
    assert flagged.decision == Verdict("team-05", "team-06", ruling, "the orchestrator read both")
    loser = ranked(SALT, pair_0506())[1]
    assert (loser in {entry.team for entry in resolution.displaced}) is ruling
    review = resolution.payload(run)["reviews"][0]
    assert review["decided_by"] == "orchestrator" and review["agree"] is False


def test_the_orchestrator_rules_only_on_a_disagreement() -> None:
    case = Registry().case(pair_0506())
    with pytest.raises(RegistryError, match="only on a disagreement"):
        review_and_resolve(
            case, rules=(always(True),), orchestrator=[Verdict("team-05", "team-06", False, "r")]
        )
    case = Registry().case(field())
    with pytest.raises(RegistryError, match="not under review"):
        review_and_resolve(
            case,
            rules=(always(True), always(False)),
            orchestrator=[Verdict("team-01", "team-02", False, "r")],
        )


def test_judge_takes_only_the_case_collisions() -> None:
    case = Registry().case(field())
    run = run_collision_review(case.theses, SALT, review=Reviewer(always(True)))
    real = deterministic_collisions(case.theses)
    forged = [
        [],
        real[:1],
        real + [Collision("team-04", "team-07", 0.0, "deterministic")],
        [dataclasses.replace(real[0], reason="review"), *real[1:]],
        [(c.a, c.b, c.jaccard, c.reason) for c in real],
    ]
    for collisions in forged:
        with pytest.raises(RegistryError, match="not this case's"):
            resolve(
                collisions,
                run.first,
                run.second,
                SALT,
                case=case,
                commitment=priority_commitment(SALT),
            )
    with pytest.raises(RegistryError, match="ReviewCase"):
        judge(real, run.first, run.second, case=case.theses)  # type: ignore[arg-type]


def test_both_reviewers_must_judge_exactly_the_review_pairs() -> None:
    case = Registry().case(pair_0506())
    real = deterministic_collisions(case.theses)
    good = [Verdict("team-05", "team-06", True, "same carry")]
    bad_sets = [
        ([], "did not judge"),
        (good + [Verdict("team-01", "team-05", True, "r")], "not under review"),
        (good + [Verdict("team-06", "team-05", True, "r")], "twice"),
        ([Verdict("team-05", "team-06", 1, "r")], "bool"),
        ([Verdict("team-05", "team-06", True, "")], "reason"),
        ([Verdict("team-05", "team-05/standing", True, "r")], "two different teams"),
        ([("team-05", "team-06", True)], "verdict is"),
    ]
    for verdicts, message in bad_sets:
        for first, second in ((verdicts, good), (good, verdicts)):
            with pytest.raises(RegistryError, match=message):
                judge(real, first, second, case=case)


# --------------------------------------------------------------------------------------------------
# the journal payloads


def test_collision_resolved_reveals_the_salt_and_journals(tmp_path: Path) -> None:
    theses = field()
    case, run, resolution, _ = step(Registry(), theses, rules=(in_family("F04"),))
    payload = resolution.payload(run)
    assert {key: payload[key] for key in ("salt", "commitment", "priorities")} == resolution.reveal
    assert payload["salt"] == SALT
    assert payload["commitment"] == hashlib.sha256(bytes.fromhex(payload["salt"])).hexdigest()
    assert payload["priorities"] == {team: prio(SALT, team) for team in sorted(theses)}
    assert payload["order"] == ranked(SALT, theses)
    assert payload["theses"]["team-03"] == {
        "thesis_sha256": registry.thesis_digest(theses["team-03"]),
        "primary_family": "F01",
    }
    assert payload["reviewers"] == run.evidence()
    assert set(payload["kept"]) | {item["team"] for item in payload["displaced"]} == set(theses)
    assert payload["unresolved_collision"] == []
    path = journal.initialize(tmp_path / "journal.jsonl")
    journal.append(path, "collision_resolved", payload)
    assert journal.read(path)[-1].payload == json.loads(json.dumps(payload))


def test_the_payload_needs_the_run_this_resolution_used() -> None:
    case = Registry().case(field())
    run, resolution = review_and_resolve(case, rules=(always(True),))
    other = run_collision_review(case.theses, SALT, review=Reviewer(always(False)))
    nothing = run_collision_review(
        {t: field()[t] for t in ("team-01", "team-02")}, SALT, review=Reviewer(always(True))
    )
    for wrong in (other, nothing):
        with pytest.raises(RegistryError, match="not the one"):
            resolution.payload(wrong)
    for broken in (
        lambda: dataclasses.replace(run, seats=run.seats[:1]),
        lambda: dataclasses.replace(run, seats=run.seats[::-1]),
        lambda: dataclasses.replace(run, pairs=()),
    ):
        with pytest.raises(RegistryError, match="both seats"):
            broken()


def test_the_other_payloads_journal(tmp_path: Path) -> None:
    theses = field()
    path = journal.initialize(tmp_path / "journal.jsonl")
    registered = registry.registered_payload("team-02", theses["team-02"])
    assert registered["signal_tokens"] == sorted(signal_tokens(theses["team-02"]))
    assert registered["thesis_sha256"] == registry.thesis_digest(
        canonical_thesis(theses["team-02"])
    )
    assert registered["receipt_sha256"] == registered["thesis_sha256"]  # the kit's: canonical
    assert registered["thesis"] == canonical_thesis(theses["team-02"])
    journal.append(path, "thesis_registered", registered)
    *_, resolution, book = step(Registry(), theses, rules=(in_family("F04"),))
    for issued in resolution.directive_payloads():
        assert issued["text"] == directive_text(issued["taken_families"], issued["loop"])
        journal.append(path, "directive_issued", issued)
    with pytest.raises(RegistryError, match="mid-loop"):
        book.payload()
    journal.append(path, "registry_frozen", settle(book, rules=(in_family("F04"),)).payload())
    kinds = [record.event_type for record in journal.read(path)]
    assert kinds == [
        "thesis_registered",
        "directive_issued",
        "directive_issued",
        "directive_issued",
        "registry_frozen",
    ]


def test_the_digest_is_the_kit_receipts() -> None:
    """The kit's ``t8 thesis register`` hashes sort_keys, compact, ASCII JSON (kit.cmd_thesis)."""

    doc = field()["team-07"]
    body = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    assert registry.thesis_digest(doc) == hashlib.sha256(body).hexdigest()
    assert registry.thesis_digest(dict(reversed(list(doc.items())))) == registry.thesis_digest(doc)


# --------------------------------------------------------------------------------------------------
# the directive


def realistic():
    """The realistic field resolved: the rule's loser in F01, the reviewed loser in F04 (the
    reviewers flag only that family), and the cap's excess in F08."""

    theses = field()
    *_, resolution, _ = step(Registry(), theses, rules=(in_family("F04"),))
    return theses, resolution


def test_directive_labels_only() -> None:
    """A directive names the taken families by label and states the loop, for EVERY family of the
    taxonomy and every loop. It holds:
    - no team id (all of POLICY.teams);
    - no signal token, input, transform or horizon of the realistic field;
    - no thesis text;
    - no number but the loop. The re-thesis minutes (POLICY.budget.rethesis_minutes) are
      deliberately left out; the segment prompt states the time left on its own.
    An official label holding a digit fails here loudly: ``directive_text`` refuses it."""

    for fid, label in POLICY.taxonomy.families:
        assert not re.search(r"[0-9]", label), f"official label of {fid} holds a digit: {label!r}"
    theses, resolution = realistic()
    assert {entry.reason for entry in resolution.displaced} == {
        "deterministic",
        "review",
        "family_cap",
    }
    labels = dict(POLICY.taxonomy.families)
    every = [fid for fid, _ in POLICY.taxonomy.families]
    sets = [[fid] for fid in every] + [every]
    sets += [list(entry.taken_families) for entry in resolution.displaced]
    skeletons = set()
    for taken in sets:
        for loop in range(1, MAX_LOOPS + 1):
            for stands in (False, True):
                text = directive_text(taken, loop, previous_stands=stands)
                assert "\n" not in text
                assert not TEAM_PATTERN.search(text)
                assert not any(team in text.lower() for team in POLICY.teams)
                assert re.findall(r"[0-9]+", text) == [str(loop)], text
                assert not re.search(r"\bF[0-9]{2}\b", text)  # ids are never shown
                for fid, label in POLICY.taxonomy.families:
                    named = re.search(rf"(?<!\w){re.escape(label)}(?!\w)", text) is not None
                    assert named is (fid in taken), (fid, text)
                listed = "; ".join(labels[fid] for fid in every if fid in taken)
                phrase = re.compile(rf"(?<!\w){re.escape(listed)}(?!\w)")
                assert len(phrase.findall(text)) == 1
                rest = phrase.sub("<labels>", text)
                skeletons.add(rest.replace(str(loop), "#"))
                for doc in theses.values():
                    assert not any(token in text for token in signal_tokens(doc))
                    for signal in doc["signals"]:
                        for word in (*signal["inputs"], signal["transform"], signal["horizon"]):
                            assert not re.search(rf"\b{re.escape(word.lower())}\b", rest.lower())
                    for key in ("mechanism", "selection_rule", "stop_logic", "falsifier"):
                        assert doc[key] not in text
    assert len(skeletons) == 2  # one fixed text with and one without previous_stands


@pytest.mark.parametrize(
    ("fid", "label"),
    [
        ("F11", "calendar (24/7 patterns)"),
        ("F14", "other (2)"),
        ("F01", "momentum; reversal"),
        ("F02", "trend. breakout"),
        ("F01", "trend / breakout"),  # an official label, but another family's
    ],
)
def test_a_label_from_outside_the_taxonomy_never_reaches_a_directive(fid: str, label: str) -> None:
    """I1: only a family's official, digit-free label renders."""

    families = tuple((f, label if f == fid else lab) for f, lab in POLICY.taxonomy.families)
    policy = dataclasses.replace(
        POLICY, taxonomy=dataclasses.replace(POLICY.taxonomy, families=families)
    )
    with pytest.raises(RegistryError, match="official taxonomy label"):
        directive_text([fid], 1, policy=policy)
    assert directive_text([f for f, _ in families if f != fid][:1], 1, policy=policy)


@pytest.mark.parametrize("label", ["calendar (24/7 patterns)", "momentum; reversal", "trend. x"])
def test_an_official_label_that_breaks_the_directive_is_refused(monkeypatch, label: str) -> None:
    """I1: were an OFFICIAL label ever to hold a digit, the separator or a full stop, the directive
    would refuse it loudly rather than send it."""

    families = tuple((f, label if f == "F11" else lab) for f, lab in POLICY.taxonomy.families)
    policy = dataclasses.replace(
        POLICY, taxonomy=dataclasses.replace(POLICY.taxonomy, families=families)
    )
    monkeypatch.setattr(registry, "POLICY", policy)  # the official taxonomy itself
    with pytest.raises(RegistryError, match="official taxonomy label"):
        directive_text(["F11"], 1, policy=policy)
    assert directive_text(["F01"], 1, policy=policy)


def test_the_directive_names_every_full_family() -> None:
    theses, resolution = realistic()
    kept = [theses[team]["primary_family"] for team in resolution.kept]
    full = {f for f in kept if kept.count(f) >= POLICY.taxonomy.max_teams_per_family}
    assert full == {"F01", "F08"}  # F01 seats the rule's winner and team-03
    for entry in resolution.displaced:
        assert entry.taken_families == tuple(
            fid for fid in thesis.family_ids() if fid in full or fid == entry.family
        )


def test_the_own_family_is_advice_not_a_ban() -> None:
    """M8: the directive's own family is advice. A re-thesis there with a new mechanism is reviewed
    like any other and may be seated; only a full family is refused outright, by the cap."""

    *_, resolution, book = step(Registry(), pair_0506(), rules=(always(True),))
    (entry,) = resolution.displaced
    assert entry.taken_families == ("F04",)
    text = directive_payload(entry)["text"]
    assert "likely to be refused" in text
    fresh = make(
        "F04",
        [sig("funding", horizon="30d", transform="term structure")],
        direction="long",
        data=("bars", "funding", "benchmark"),
        mechanism="A different carry idea.",
    )
    same = lambda a, b: a["mechanism"] == b["mechanism"]  # noqa: E731
    *_, again, after = step(book, {entry.team: fresh}, rules=(same,))
    assert again.displaced == () and after.entries[entry.team].status == "seated"


@pytest.mark.parametrize("loop", [0, -1, MAX_LOOPS + 1, True, 1.0, "1"])
def test_a_directive_loop_is_one_of_the_policy_loops(loop) -> None:
    assert MAX_LOOPS == 2
    with pytest.raises(RegistryError, match="loop"):
        directive_text(["F01"], loop)


def test_the_loop_bound_comes_from_the_policy() -> None:
    policy = dataclasses.replace(
        POLICY, budget=dataclasses.replace(POLICY.budget, max_rethesis_loops=3)
    )
    assert directive_text(["F01"], 3, policy=policy).startswith("Re-thesis 3:")


@pytest.mark.parametrize(
    "families", [[], ["F15"], ["F01", "F01"], "F01", ["cross-sectional momentum"], [1]]
)
def test_a_directive_names_known_families(families) -> None:
    with pytest.raises(RegistryError, match="taken_families"):
        directive_text(families, 1)


def test_directive_labels_follow_the_taxonomy_order() -> None:
    text = directive_text(["F08", "F01"], 1)
    assert "cross-sectional momentum; volatility / risk." in text


def test_every_family_and_loop_round_trips_to_a_prompt() -> None:
    for fid, _ in POLICY.taxonomy.families:
        for loop in range(1, MAX_LOOPS + 1):
            for stands in (False, True):
                text = directive_text([fid], loop, previous_stands=stands)
                assert directive_prompt_block(text) == text
    every = directive_text([fid for fid, _ in POLICY.taxonomy.families], 1)
    assert directive_prompt_block(every) == every


def test_only_a_genuine_directive_reaches_a_prompt() -> None:
    text = directive_text(["F01", "F08"], 2)
    stands = directive_text(["F04"], 1, previous_stands=True)
    assert directive_prompt_block(text) == text
    assert directive_prompt_block(stands) == stands
    forged = [
        text.replace("Re-thesis 2", "Re-thesis 02"),
        text.replace("Re-thesis 2", "Re-thesis 3"),
        text.replace("cross-sectional momentum", "close|xs_rank|168h"),
        text.replace("cross-sectional momentum", "F01"),
        text.replace(
            "cross-sectional momentum; volatility / risk",
            "volatility / risk; cross-sectional momentum",
        ),
        text.replace("overlaps another registration", "overlaps team-07"),
        text + " Ask team-07.",
        text + "\n",
        "Choose a primary family other than F04.",
        stands + _ADDED,
        "",
    ]
    for item in forged:
        with pytest.raises(RegistryError, match="not sent"):
            directive_prompt_block(item)
    with pytest.raises(RegistryError):
        directive_prompt_block(None)  # type: ignore[arg-type]


def test_a_directive_reaches_the_next_segment_prompt() -> None:
    _, resolution = realistic()
    text = resolution.directive_payloads()[0]["text"]
    for kind in ("thesis", "research"):
        prompt = runtime.segment_prompt(
            kind,
            POLICY,
            round_label="1",
            remaining_seconds=POLICY.budget.rethesis_minutes * 60,
            deadline_utc="2026-10-12T14:03Z",
            directives=[directive_prompt_block(text)],
        )
        assert f"- {text}" in prompt


# --------------------------------------------------------------------------------------------------
# the registry: loops and the stuck thesis (R-STUCK-THESIS)


def test_round_one_holds_every_team_and_issues_the_directives() -> None:
    theses = field()
    case, _, resolution, book = step(Registry(), theses, rules=(in_family("F04"),))
    assert case.incumbents == frozenset() and case.candidates == tuple(sorted(theses))
    assert case.standing == frozenset() and dict(case.loops) == dict.fromkeys(theses, 0)
    assert set(book.entries) == set(theses)  # no team is ever removed
    displaced = {entry.team for entry in resolution.displaced}
    assert set(book.displaced) == displaced and len(displaced) == 3
    assert set(book.theses) == set(theses) - displaced
    for team in displaced:
        assert book.entries[team].thesis == canonical_thesis(theses[team])  # last, not in force
        assert (book.entries[team].status, book.entries[team].loops) == ("displaced", 1)
    issued = resolution.directive_payloads()
    assert sorted(item["team"] for item in issued) == sorted(displaced)
    assert {item["loop"] for item in issued} == {1}
    assert not any(item["previous_stands"] for item in issued)
    in_force_invariant(book)


def test_a_stuck_team_proceeds_flagged_with_its_last_thesis(tmp_path: Path) -> None:
    pair = {team: field()[team] for team in ("team-01", "team-02")}
    winner, loser = ranked(SALT, pair)
    *_, resolution, book = step(Registry(), pair)
    assert book.entries[loser].loops == 1
    attempts = [copy_of(pair[winner], f"copy {n}") for n in (1, 2)]
    for loop, attempt in enumerate(attempts, start=1):
        assert resolution.displacement(loser).loop == loop
        assert book.entries[loser].status == "displaced"
        case, run, resolution, book = step(book, {loser: attempt})
    entry = resolution.displacement(loser)
    assert entry.loop is None and entry.unresolved and not entry.fallback
    assert resolution.unresolved == (loser,) and resolution.directive_payloads() == []
    with pytest.raises(RegistryError, match="no re-thesis loop left"):
        directive_payload(entry)
    stuck = book.entries[loser]
    assert stuck.status == "unresolved_collision"
    assert stuck.thesis == attempts[-1]  # the LAST registered thesis
    assert stuck.unresolved == Unresolved("F01", "deterministic", (winner,), MAX_LOOPS)
    assert book.theses[loser] == attempts[-1] and book.unresolved == (loser,)
    assert set(book.entries) == set(pair)
    resolved = resolution.payload(run)
    assert resolved["unresolved_collision"] == [loser]
    assert resolved["displaced"][0]["unresolved_collision"] is True
    frozen = book.payload()
    assert frozen["unresolved_collision"] == [loser]
    assert frozen["theses"][loser]["status"] == "unresolved_collision"
    assert frozen["theses"][loser]["unresolved_collision"] == {
        "family": "F01",
        "reason": "deterministic",
        "by": [winner],
        "loops": MAX_LOOPS,
    }
    assert Registry.from_payload(json.loads(json.dumps(frozen))) == book
    path = journal.initialize(tmp_path / "journal.jsonl")
    journal.append(path, "collision_resolved", resolved)
    journal.append(path, "registry_frozen", frozen)


def test_a_displaced_team_that_does_not_register_is_reviewed_again() -> None:
    pair = {team: field()[team] for team in ("team-01", "team-02")}
    winner, loser = ranked(SALT, pair)
    *_, book = step(Registry(), pair)
    for loop in range(2, MAX_LOOPS + 1):
        case, _, resolution, book = step(book, {})
        assert case.candidates == (loser,) and case.theses[loser] == canonical_thesis(pair[loser])
        assert book.entries[loser].loops == loop
    *_, resolution, book = step(book, {})
    assert book.entries[loser].status == "unresolved_collision"
    assert book.theses[loser] == canonical_thesis(pair[loser]) and set(book.entries) == set(pair)


def test_a_flagged_team_clears_its_flag_by_re_registering() -> None:
    pair = {team: field()[team] for team in ("team-01", "team-02")}
    winner, loser = ranked(SALT, pair)
    *_, book = step(Registry(), pair)
    with pytest.raises(RegistryError, match="mid-loop"):
        book.open_round()
    book = settle(book)
    assert book.unresolved == (loser,)
    book = book.open_round()
    assert {entry.loops for entry in book.entries.values()} == {0}
    assert book.unresolved == (loser,)  # a new round keeps the flag
    *_, resolution, cleared = step(book, {loser: unique("F09", 0)})
    assert resolution.displaced == ()
    assert cleared.entries[loser] == Entry(registry._dump(unique("F09", 0)))
    assert cleared.unresolved == () and cleared.theses[loser] == unique("F09", 0)


# --------------------------------------------------------------------------------------------------
# the registry: joint re-registration (R-JOINT-REREGISTRATION)


def standing_field(*families: str, start: int = 0) -> dict[str, dict]:
    return {team: unique(f, n) for n, (team, f) in enumerate(zip(POLICY.teams, families), start)}


def test_round_two_re_registrations_are_one_joint_case() -> None:
    book = Registry.of(standing_field("F01", "F02", "F03", "F04"))
    a, b, c, d = POLICY.teams[:4]
    case = book.case({a: unique("F09", 8), b: unique("F10", 9), "team-15": unique("F11", 10)})
    assert case.incumbents == {c, d} and case.standing == {a, b}
    assert case.candidates == (a, b, "team-15")
    assert case.theses[a + "/standing"] == book.theses[a]
    assert case.settled == {c, d, a + "/standing", b + "/standing"}
    *_, resolution, after = step(book, {a: unique("F09", 8), b: unique("F10", 9)})
    assert resolution.displaced == () and after.theses[a] == unique("F09", 8)
    in_force_invariant(after)


def test_unchanged_incumbents_outrank_changers() -> None:
    teams = POLICY.teams[:4]
    top = ranked(SALT, teams)[0]
    incumbent = next(team for team in teams if team != top)
    book = Registry.of({t: unique(f"F0{n + 1}", n) for n, t in enumerate(teams)})
    *_, resolution, after = step(book, {top: copy_of(book.theses[incumbent])})
    entry = resolution.displacement(top)
    assert entry.by == (incumbent,) and entry.reason == "deterministic"
    assert entry.fallback and entry.loop == 1 and not entry.unresolved
    issued = directive_payload(entry)
    assert issued["previous_stands"] is True and issued["text"].endswith(_ADDED)
    assert after.theses[top] == book.theses[top] and after.entries[top].loops == 1
    in_force_invariant(after)


def test_a_changer_with_no_loops_left_keeps_its_standing_thesis_unflagged() -> None:
    teams = POLICY.teams[:4]
    top = ranked(SALT, teams)[0]
    incumbent = next(team for team in teams if team != top)
    book = Registry.of({t: unique(f"F0{n + 1}", n) for n, t in enumerate(teams)})
    original = book.theses[top]
    for loop in [*range(1, MAX_LOOPS + 1), None]:
        *_, resolution, book = step(book, {top: copy_of(book.theses[incumbent], f"try {loop}")})
        entry = resolution.displacement(top)
        assert entry.fallback and entry.loop == loop and not entry.unresolved
        assert book.entries[top].status == "seated" and book.theses[top] == original
    assert resolution.unresolved == () and resolution.directive_payloads() == []
    assert book.unresolved == () and book.entries[top].loops == MAX_LOOPS


def test_among_changers_the_priority_decides_never_the_order() -> None:
    teams = POLICY.teams[:3]
    book = Registry.of({t: unique(f"F0{n + 1}", n) for n, t in enumerate(teams)})
    target = unique("F14", 7)
    outcomes = {}
    for salt in [f"{n:02x}" * 16 for n in range(6)]:
        reference = None
        for order in itertools.permutations(teams):
            *_, resolution, after = step(book, {t: copy_of(target, f"by {t}") for t in order}, salt)
            if reference is None:
                reference = (resolution, after)
            assert (resolution, after) == reference, order
        resolution, after = reference
        winner = ranked(salt, teams)[0]
        assert resolution.seated[winner] == winner
        assert after.theses[winner]["primary_family"] == "F14"
        for loser in ranked(salt, teams)[1:]:
            assert resolution.displacement(loser).by == (winner,)
            assert resolution.displacement(loser).fallback
            assert after.theses[loser] == book.theses[loser]
        outcomes[salt] = winner
        in_force_invariant(after)
    assert len(set(outcomes.values())) > 1  # the salt picks the winner, not the team id


def _cap_setup(salt: str):
    """W in F08 and I in F14 are unchanged; X (F08) and Z (F02) re-register. Z moves into F08 and
    is cleared by the reviewers; X copies I."""

    w, x, z, i = POLICY.teams[:4]
    book = Registry.of(
        {w: unique("F08", 0), x: unique("F08", 1), z: unique("F02", 2), i: unique("F14", 3)}
    )
    moves = {z: unique("F08", 5), x: copy_of(book.theses[i])}
    return book, moves, w, x, z, i


def test_a_fallback_that_would_overfill_the_family_enters_the_loop() -> None:
    salt = next(
        s
        for s in (f"{n:02x}" * 16 for n in range(64))
        if prio(s, POLICY.teams[2]) > prio(s, POLICY.teams[1])
    )
    book, moves, w, x, z, i = _cap_setup(salt)
    *_, resolution, after = step(book, moves, salt)
    assert resolution.seated[z] == z  # Z (higher priority) takes the F08 seat X left
    entry = resolution.displacement(x)
    assert (entry.reason, entry.by, entry.fallback, entry.loop) == ("deterministic", (i,), False, 1)
    assert after.entries[x].status == "displaced" and x not in after.theses
    assert after.entries[x].thesis == moves[x]  # its last registered thesis, for the loop
    in_force_invariant(after)
    # the other priority: X falls back first, and Z then meets the cap and falls back itself
    salt = next(s for s in (f"{n:02x}" * 16 for n in range(64)) if prio(s, x) > prio(s, z))
    *_, resolution, after = step(book, moves, salt)
    assert resolution.seated[x] == x + "/standing" and resolution.seated[z] == z + "/standing"
    assert resolution.displacement(z).reason == "family_cap"
    assert after.theses == book.theses
    in_force_invariant(after)


def test_a_fallback_that_would_collide_enters_the_loop() -> None:
    w, x, z, i = POLICY.teams[:4]
    salt = next(s for s in (f"{n:02x}" * 16 for n in range(64)) if prio(s, z) > prio(s, x))
    book = Registry.of(
        {w: unique("F09", 0), x: unique("F08", 1), z: unique("F02", 2), i: unique("F14", 3)}
    )
    moves = {z: copy_of(book.theses[x], "Z takes X's idea"), x: copy_of(book.theses[i])}
    case, _, resolution, after = step(book, moves, salt)
    rule = {
        (c.a, c.b)
        for c in deterministic_collisions(case.theses, incumbents=case.settled)
        if c.reason == "deterministic"
    }
    assert tuple(sorted((x + "/standing", z))) in rule  # the fallback was judged in the batch
    assert resolution.seated[z] == z
    entry = resolution.displacement(x)
    assert not entry.fallback and entry.loop == 1
    assert after.entries[x].status == "displaced"
    in_force_invariant(after)


def test_an_unchanged_registration_is_no_registration() -> None:
    book = Registry.of(standing_field("F01", "F02"))
    a = POLICY.teams[0]
    case = book.case({a: json.loads(json.dumps(book.theses[a]))})
    assert case.candidates == () and case.incumbents == frozenset(book.entries)
    *_, resolution, after = step(book, {a: book.theses[a]})
    assert after == book and resolution.kept == tuple(sorted(book.entries))


def test_advance_refuses_a_foreign_or_undecided_resolution() -> None:
    theses = field()
    case, _, resolution, book = step(Registry(), theses, rules=(in_family("F04"),))
    later = book.case({})
    with pytest.raises(RegistryError, match="not this case's"):
        book.advance(later, resolution)
    with pytest.raises(RegistryError, match="not built from this registry"):
        book.advance(case, resolution)
    team = sorted(book.theses)[0]
    altered = Registry(
        {**book.entries, team: Entry(registry._dump(copy_of(book.theses[team], "edited")))}
    )
    _, settled_resolution = review_and_resolve(later)
    assert book.advance(later, settled_resolution).entries.keys() == book.entries.keys()
    with pytest.raises(RegistryError, match="not built from this registry"):
        altered.advance(later, settled_resolution)
    _, split = review_and_resolve(case, rules=(always(True), always(False)))
    with pytest.raises(RegistryError, match="orchestrator must rule"):
        Registry().advance(case, split)


def test_a_frozen_payload_is_checked() -> None:
    rules = (in_family("F04"),)
    book = settle(step(Registry(), field(), rules=rules)[3], rules=rules)
    payload = json.loads(json.dumps(book.payload()))
    assert Registry.from_payload(payload) == book
    team = sorted(payload["theses"])[0]
    tampered = json.loads(json.dumps(payload))
    tampered["theses"][team]["thesis"]["direction"] = "long"
    with pytest.raises(RegistryError, match="digest"):
        Registry.from_payload(tampered)
    for key, value in (("status", "displaced"), ("loops", 9), ("status", "gone")):
        broken = json.loads(json.dumps(payload))
        broken["theses"][team][key] = value
        with pytest.raises(RegistryError):
            Registry.from_payload(broken)
    flagless = json.loads(json.dumps(payload))
    flagless["unresolved_collision"] = []
    stuck = book.unresolved[0]
    with pytest.raises(RegistryError, match="rebuild"):
        Registry.from_payload(flagless)
    flagless = json.loads(json.dumps(payload))
    flagless["theses"][stuck]["unresolved_collision"] = None
    with pytest.raises(RegistryError, match="flag"):
        Registry.from_payload(flagless)
    for broken in ({}, {"theses": []}, {"theses": {team: {"thesis_sha256": "0"}}}, None):
        with pytest.raises(RegistryError):
            Registry.from_payload(broken)  # type: ignore[arg-type]


def test_a_review_case_is_well_formed() -> None:
    theses = three_in_f08()
    good = ReviewCase.build(theses, incumbents={"team-10"})
    assert dict(good.loops) == {"team-11": 0, "team-12": 0}
    standing = {**theses, "team-12/standing": unique("F02", 1)}
    bad = [
        lambda: ReviewCase.build(theses, loops={"team-11": 0}),  # a candidate without loops
        lambda: ReviewCase.build(
            theses, loops={**dict.fromkeys(theses, 0)}, incumbents={"team-10"}
        ),
        lambda: ReviewCase.build(theses, loops=dict.fromkeys(theses, MAX_LOOPS + 1)),
        lambda: ReviewCase.build(theses, loops=dict.fromkeys(theses, True)),
        lambda: ReviewCase.build(theses, incumbents={"team-99"}),
        lambda: ReviewCase.build(theses, standing={"team-11"}),  # no standing slot
        lambda: ReviewCase.build(standing),  # a standing slot of no changer
        lambda: ReviewCase.build(standing, incumbents={"team-12"}, standing={"team-12"}),
        lambda: dataclasses.replace(good, slots=good.slots[::-1]),
    ]
    for build in bad:
        with pytest.raises(RegistryError):
            build()
    assert ReviewCase.build(standing, standing={"team-12"}).settled == {"team-12/standing"}
    with pytest.raises(RegistryError, match="flagged"):
        ReviewCase.build(theses, flagged={"team-11"})  # a candidate with no standing thesis
    flagged = ReviewCase.build(theses, incumbents={"team-10"}, flagged={"team-10"})
    assert flagged.flagged == {"team-10"}


def test_the_registry_is_deeply_immutable() -> None:
    """M5: nothing handed out by a registry or a case reaches back into it."""

    theses = field()
    book = Registry.of(theses)
    theses["team-01"]["direction"] = "short"
    assert book.theses["team-01"]["direction"] == "long-short"
    book.theses["team-01"]["signals"][0]["inputs"].append("open")
    book.entries["team-01"].thesis["direction"] = "short"
    assert book.theses["team-01"] == canonical_thesis(field()["team-01"])
    case = book.case({})
    case.theses["team-02"]["direction"] = "short"
    assert case.theses["team-02"] == canonical_thesis(field()["team-02"])
    assert book.case({}) == case
    with pytest.raises(TypeError):
        book.entries["team-99"] = book.entries["team-01"]  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        book.entries["team-01"].status = "displaced"  # type: ignore[misc]
    with pytest.raises(TypeError):
        case.loops["team-01"] = 1  # type: ignore[index]


def test_the_policy_is_threaded_through_the_registry() -> None:
    """M9: a registry validates and reviews under its own policy."""

    strict = dataclasses.replace(
        POLICY, taxonomy=dataclasses.replace(POLICY.taxonomy, mechanism_max_chars=10)
    )
    with pytest.raises(RegistryError, match="mechanism"):
        Registry.of(field(), strict)
    with pytest.raises(RegistryError, match="mechanism"):
        Registry(policy=strict).case(field())
    roomy = dataclasses.replace(
        POLICY, taxonomy=dataclasses.replace(POLICY.taxonomy, max_teams_per_family=3)
    )
    case = Registry(policy=roomy).case(three_in_f08())
    assert case.policy is roomy
    assert Registry.of(three_in_f08(), roomy).policy is roomy
    assert Registry.of(three_in_f08(), roomy).case({}).policy is roomy
    assert step(Registry(policy=roomy), three_in_f08())[2].displaced == ()


def test_a_registry_refuses_a_malformed_entry() -> None:
    body = registry._dump(field()["team-01"])
    flag = Unresolved("F01", "deterministic", ("team-02",), MAX_LOOPS)
    for entries in (
        {"team-01": Entry(body, "displaced", 0)},  # a displaced team holds a directive
        {"team-01": Entry(body, "seated", MAX_LOOPS + 1)},
        {"team-01": Entry(body, "unresolved_collision", MAX_LOOPS)},  # no flag
        {"team-01": Entry(body, "seated", 0, flag)},  # a flag on a seated team
        {"team-01": Entry(body, "gone")},  # type: ignore[arg-type]
        {"alpha": Entry(body)},
        {"team-01": body},
    ):
        with pytest.raises(RegistryError):
            Registry(entries)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------------
# the verdict cache (R-VERDICT-CACHE)


def asked_pairs(prompts: list[str]) -> list[list[tuple[str, str]]]:
    return [_PAIR_LINE.findall(prompt) for prompt in prompts]


def test_an_unchanged_pair_is_never_sent_again() -> None:
    theses = field()
    first = Reviewer(in_family("F04"))
    *_, resolution, book = step(Registry(), theses, reviewer=first)
    assert len(first.prompts) == 2 and len(_PAIR_LINE.findall(first.prompts[0])) == 6
    assert len(book.cache) == 6
    loop = Reviewer(always(True))  # it would flip every verdict, were it asked
    case, run, again, after = step(book, {}, reviewer=loop)
    assert loop.prompts == [] and run.pairs == () and run.seats == ()
    assert case.candidates == tuple(sorted(book.displaced))
    assert again.reviews and all(item.reused for item in again.reviews)
    assert {d.team: d.reason for d in again.displaced} == {
        d.team: d.reason for d in resolution.displaced
    }
    assert after.cache == book.cache
    assert again.payload(run)["reviews"][0]["reused"] is True


def test_a_changed_pair_is_sent_again() -> None:
    *_, resolution, book = step(Registry(), pair_0506(), rules=(always(True),))
    (loser,) = (entry.team for entry in resolution.displaced)
    fresh = make(
        "F04",
        [sig("funding", horizon="30d", transform="term structure")],
        direction="long",
        data=("bars", "funding", "benchmark"),
        mechanism="A different carry idea.",
    )
    reviewer = Reviewer(always(False))
    _, run, again, after = step(book, {loser: fresh}, reviewer=reviewer)
    assert run.pairs == (tuple(sorted(pair_0506())),)  # the loser's slot holds a new thesis
    assert [len(pairs) for pairs in asked_pairs(reviewer.prompts)] == [1, 1]
    assert again.reviews[0].reused is False and again.displaced == ()
    assert len(after.cache) == 2  # the old pair's verdict stays; the new pair's joins it


def test_a_reused_split_keeps_its_ruling() -> None:
    ruling = [Verdict("team-05", "team-06", True, "the orchestrator read both")]
    _, run, resolution, book = step(
        Registry(), pair_0506(), rules=(always(True), always(False)), orchestrator=ruling
    )
    (key,) = book.cache
    assert book.cache[key].decision == Judged(True, "the orchestrator read both")
    loop = Reviewer(always(False))
    _, run_two, again, after = step(book, {}, reviewer=loop)  # no ruling: the cached one stands
    assert loop.prompts == [] and again.final
    replayed = Registry().replay(
        [resolution.payload(run), again.payload(run_two)], commitment=priority_commitment(SALT)
    )
    assert replayed == after  # the journaled ruling replays too
    (review,) = again.reviews
    assert review.reused and review.decided_by == "orchestrator" and review.collide is True
    assert [d.team for d in again.displaced] == [d.team for d in resolution.displaced]
    with pytest.raises(RegistryError, match="reused"):
        step(book, {}, reviewer=loop, orchestrator=ruling)


def test_the_cache_key_ignores_which_slot_holds_which_thesis() -> None:
    near = {
        "team-01": make("F01", [sig("close")], direction="long"),
        "team-02": make("F01", [sig("open_interest")], direction="short", data=("funding",)),
    }
    *_, book = step(Registry(), near)  # judged apart; the key is the two digests
    book = book.open_round()
    reviewer = Reviewer(always(True))
    moves = {"team-01": unique("F09", 0), "team-03": near["team-01"]}  # team-03 takes the thesis
    case, run, resolution, after = step(book, moves, reviewer=reviewer)
    assert ("team-02", "team-03") not in run.pairs
    review = next(r for r in resolution.reviews if (r.a, r.b) == ("team-02", "team-03"))
    assert review.reused and review.collide is False
    assert "team-03" in resolution.kept and after.theses["team-03"] == near["team-01"]


def test_two_pairs_with_the_same_theses_get_one_verdict() -> None:
    """A thesis copied byte for byte: its two pairs with a third team share one key, so one is
    asked and the other reuses its answer in the same batch."""

    third = make("F01", [sig("open_interest")], direction="short", data=("funding",))
    copy = make("F01", [sig("close")], direction="long")
    theses = {"team-01": copy, "team-02": copy, "team-03": third}
    reviewer = Reviewer(always(False))
    _, run, resolution, after = step(Registry(), theses, reviewer=reviewer)
    assert run.pairs == (("team-01", "team-03"),)
    reused = next(r for r in resolution.reviews if (r.a, r.b) == ("team-02", "team-03"))
    assert reused.reused and reused.collide is False and len(after.cache) == 1
    run_verdict = run.first[0]
    with pytest.raises(RegistryError, match="reused"):
        judge(
            deterministic_collisions(theses),
            [run_verdict, Verdict("team-02", "team-03", True, "asked anyway")],
            run.second,
            case=Registry().case(theses),
        )


def test_the_cache_makes_the_result_order_independent() -> None:
    theses = field()
    *_, book = step(Registry(), theses, rules=(in_family("F04"),))
    teams = sorted(book.displaced)
    retries = {team: unique("F09", n) for n, team in enumerate(teams)}
    outcomes = set()
    for order in itertools.permutations(teams):
        reviewer = Reviewer(always(False))
        _, run, resolution, after = step(book, {t: retries[t] for t in order}, reviewer=reviewer)
        outcomes.add(json.dumps(resolution.payload(run), sort_keys=True))
        assert after.cache == step(book, retries)[3].cache
    assert len(outcomes) == 1


def test_a_restart_rebuilds_the_cache_and_the_registry_from_the_journal(tmp_path: Path) -> None:
    path = journal.initialize(tmp_path / "journal.jsonl")
    rules = (in_family("F04"),)
    book, round_one = Registry(), []
    for registrations in (field(), {}, {}):
        _, run, resolution, book = step(book, registrations, rules=rules)
        journal.append(path, "collision_resolved", resolution.payload(run))
        round_one.append(resolution.payload(run))
    journal.append(path, "registry_frozen", book.payload())
    records = journal.read(path)
    resolved = [r.payload for r in records if r.event_type == "collision_resolved"]
    commitment = priority_commitment(SALT)
    assert Registry().replay(resolved, commitment=commitment) == book  # from the journal alone
    assert registry.cache_from_payload(resolved[-1]) == book.cache
    frozen = next(r.payload for r in records if r.event_type == "registry_frozen")
    restarted = Registry.from_payload(frozen)
    assert restarted == book and restarted.cache == book.cache
    # round 2 continues from the frozen registry; its replay reproduces the round as well
    mover = sorted(book.theses)[0]
    _, run, resolution, two = step(book.open_round(), {mover: unique("F14", 9)})
    assert restarted.open_round().replay([resolution.payload(run)], commitment=commitment) == two
    for key, value in (("salt", OTHER_SALT), ("registrations", {})):
        broken = {**resolved[1], key: value}
        with pytest.raises(RegistryError, match="does not replay"):
            Registry().replay([resolved[0], broken], commitment=commitment)
    flipped = json.loads(json.dumps(resolved[0]))
    flipped["reviews"][0]["first"]["collide"] = not flipped["reviews"][0]["first"]["collide"]
    with pytest.raises(RegistryError, match="does not replay"):
        Registry().replay([flipped], commitment=commitment)


def test_the_cache_crosses_rounds() -> None:
    *_, book = step(Registry(), pair_0506(), rules=(always(False),))
    restarted = Registry.from_payload(json.loads(json.dumps(book.payload()))).open_round()
    assert restarted.cache == book.cache and len(restarted.cache) == 1
    reviewer = Reviewer(always(True))
    newcomer = {"team-07": field()["team-07"]}  # another family: nothing to re-ask
    *_, resolution, _ = step(restarted, newcomer, reviewer=reviewer)
    assert reviewer.prompts == [] and resolution.reviews == ()


def test_a_cached_verdict_is_well_formed() -> None:
    low, high = sorted(hashlib.sha256(str(n).encode()).hexdigest() for n in range(2))
    yes, no = Judged(True, "same"), Judged(False, "apart")
    assert CachedVerdict((low, high), yes, yes).collide is True
    assert CachedVerdict((low, high), yes, no, no).collide is False
    for args in (
        ((high, low), yes, yes, None),  # unsorted
        ((low, "x" * 64), yes, yes, None),
        ((low,), yes, yes, None),
        ((low, high), yes, no, None),  # a split without its ruling
        ((low, high), yes, yes, no),  # a ruling without a split
        ((low, high), (1, "r"), yes, None),
        ((low, high), Judged(True, ""), yes, None),
    ):
        with pytest.raises(RegistryError):
            CachedVerdict(*args)  # type: ignore[arg-type]
    entry = CachedVerdict((low, high), yes, yes)
    assert CachedVerdict.from_dict(json.loads(json.dumps(entry.as_dict()))) == entry
    with pytest.raises(RegistryError, match="its own key"):
        Registry(cache={(low, low): entry})
    with pytest.raises(RegistryError, match="malformed"):
        CachedVerdict.from_dict({"theses": [low, high]})
    with pytest.raises(RegistryError, match="twice"):
        registry.cache_from_payload({"verdict_cache": [entry.as_dict(), entry.as_dict()]})
    with pytest.raises(RegistryError, match="verdict_cache"):
        registry.cache_from_payload({})


# --------------------------------------------------------------------------------------------------
# fix round 3: one canonical form (R-THESIS-CANONICAL)


def invisible_edits(doc: dict) -> dict[str, dict]:
    """The re-review's edits a reader cannot see (probe_cache [1])."""

    mechanism = doc["mechanism"]
    bull = doc["regime_expectations"]["bull"]
    return {
        "re-serialised, keys reversed": json.loads(
            json.dumps(dict(reversed(list(doc.items()))), indent=4)
        ),
        "ellipsis as three dots": {**doc, "mechanism": mechanism.replace("\u2026", "...")},
        "repeated input": {
            **doc,
            "signals": [
                {**doc["signals"][0], "inputs": doc["signals"][0]["inputs"] * 2},
                *doc["signals"][1:],
            ],
        },
        "repeated signal": {**doc, "signals": [*doc["signals"], doc["signals"][0]]},
        "NFKC-equal fullwidth letter": {
            **doc,
            "mechanism": chr(ord(mechanism[0]) - 0x41 + 0xFF21) + mechanism[1:],
        },
        "doubled space": {**doc, "mechanism": mechanism.replace(" ", "  ", 1)},
        "trailing space in a regime text": {
            **doc,
            "regime_expectations": {**doc["regime_expectations"], "bull": bull + " "},
        },
        "data_used reordered": {**doc, "data_used": list(reversed(doc["data_used"]))},
        "signals reordered": {**doc, "signals": list(reversed(doc["signals"]))},
    }


def test_an_invisible_edit_hits_the_cache() -> None:
    first = pair_0506()
    for team in first:
        first[team]["mechanism"] += " \u2026"  # registered with one ellipsis character
    *_, resolution, book = step(Registry(), first, rules=(always(True),))
    (loser,) = (entry.team for entry in resolution.displaced)
    doc = first[loser]
    assert doc["mechanism"][0].isupper()  # the fullwidth edit needs a capital A-Z
    hidden = {**doc, "mechanism": doc["mechanism"][:5] + "\u200b" + doc["mechanism"][5:]}
    with pytest.raises(RegistryError, match="U\\+200B"):  # refused, never re-rolled
        step(book, {loser: hidden})
    for name, variant in invisible_edits(doc).items():
        assert json.dumps(variant) != json.dumps(doc)  # a different text
        reviewer = Reviewer(always(False))  # would clear the pair, were it asked
        case, run, again, _ = step(book, {loser: variant}, reviewer=reviewer)
        assert reviewer.prompts == [] and run.pairs == (), name
        assert case.theses[loser] == canonical_thesis(doc), name
        assert [d.team for d in again.displaced] == [loser], name
        assert all(review.reused for review in again.reviews), name


def test_a_genuine_content_change_misses_the_cache() -> None:
    *_, resolution, book = step(Registry(), pair_0506(), rules=(always(True),))
    (loser,) = (entry.team for entry in resolution.displaced)
    doc = pair_0506()[loser]
    changed = {**doc, "mechanism": doc["mechanism"].replace("funding", "carry", 1)}
    assert canonical_thesis(changed) != canonical_thesis(doc)
    reviewer = Reviewer(always(False))
    _, run, again, _ = step(book, {loser: changed}, reviewer=reviewer)
    assert len(reviewer.prompts) == 2 and run.pairs == (tuple(sorted(pair_0506())),)
    assert again.displaced == () and not again.reviews[0].reused


def test_what_is_keyed_is_what_the_reviewer_sees() -> None:
    theses = pair_0506()
    theses["team-05"] = {
        **invisible_edits(theses["team-05"])["data_used reordered"],
        "mechanism": "Persistent  \uff46unding pays shorts; notes in /work/lane/research/x.md ",
    }
    text, labels = reviewer_input(theses, SALT)
    shown = prompt_theses(text)
    for label, slot in labels.items():
        canonical = json.dumps(shown[label], sort_keys=True, separators=(",", ":"))
        assert hashlib.sha256(canonical.encode()).hexdigest() == registry.review_digest(
            theses[slot]
        )
    planted = shown[next(label for label, slot in labels.items() if slot == "team-05")]
    assert planted["mechanism"] == "Persistent funding pays shorts; notes in [path]"
    assert planted["data_used"] == sorted(theses["team-05"]["data_used"])
    assert planted["signals"] == canonical_thesis(theses["team-05"])["signals"]


def test_the_registry_keeps_the_canonical_form_and_the_receipt_digest() -> None:
    raw = invisible_edits(field()["team-05"])["NFKC-equal fullwidth letter"]
    raw = {**raw, "data_used": list(reversed(raw["data_used"]))}
    canonical, errors = thesis.check(raw)  # the kit's verdict, on the same path
    assert errors == [] and canonical == canonical_thesis(field()["team-05"])
    book = Registry.of({"team-05": raw})
    assert book.theses["team-05"] == canonical
    payload = registry.registered_payload("team-05", raw)
    assert payload["thesis_sha256"] == registry.thesis_digest(canonical)
    assert payload["receipt_sha256"] == payload["thesis_sha256"]  # Q1: from the canonical form
    assert registry.thesis_digest(raw) != payload["receipt_sha256"]  # never the raw bytes


# --------------------------------------------------------------------------------------------------
# fix round 3: a flagged team sits off the cap (R-STUCK-OFF-CAP)


def flagged_f01() -> tuple[Registry, str, str, str, str]:
    """A and B seated in F01, D in F02; C copied A until it was flagged (probe_rulings2)."""

    a, b, c, d = POLICY.teams[:4]
    base = {a: unique("F01", 0), b: unique("F01", 1), d: unique("F02", 3)}
    book = Registry.of(base)
    *_, book = step(book, {c: copy_of(base[a], "c copies a")})
    book = settle(book)
    assert book.unresolved == (c,) and book.theses[c]["primary_family"] == "F01"
    return book.open_round(), a, b, c, d


def test_the_flagged_loser_never_blocks_the_team_it_lost_to() -> None:
    book, a, b, c, d = flagged_f01()
    _, run, resolution, after = step(book, {a: copy_of(book.theses[d], "a copies d")})
    entry = resolution.displacement(a)
    assert entry.by == (d,) and entry.fallback and entry.loop == 1
    assert resolution.seated[a] == a + "/standing" and after.theses[a] == book.theses[a]
    assert resolution.off_cap == (c,) and c in resolution.kept
    payload = resolution.payload(run)
    assert payload["off_cap"] == [c] and c in payload["kept"]
    assert after.payload()["theses"][c]["unresolved_collision"]["by"] == [a]
    in_force_invariant(after)
    # a refinement of A that collides with C's copy is seated too: C blocks nothing
    refined = copy_of(book.theses[a], "a refines its own idea")
    _, _, again, later = step(book, {a: refined})
    assert again.displaced == () and later.theses[a] == canonical_thesis(refined)


def test_a_flagged_team_counts_toward_no_cap() -> None:
    a, c, n1, n2 = POLICY.teams[:4]
    book = Registry.of({a: unique("F01", 0)})
    *_, book = step(book, {c: copy_of(book.theses[a], "c copies a")})
    book = settle(book).open_round()
    assert book.unresolved == (c,)
    *_, first, book = step(book, {n1: unique("F01", 5)})
    assert first.displaced == ()  # F01 holds A and N1; C is off the cap
    *_, second, _ = step(book, {n2: unique("F01", 6)})
    (entry,) = second.displaced
    assert (entry.team, entry.reason) == (n2, "family_cap") and c not in entry.by


def test_a_flagged_changer_falls_back_off_the_cap() -> None:
    book, a, b, c, d = flagged_f01()
    _, _, resolution, after = step(book, {c: copy_of(book.theses[b], "c copies b now")})
    entry = resolution.displacement(c)
    assert entry.fallback and not entry.unresolved
    assert resolution.seated[c] == c + "/standing" and resolution.off_cap == (c,)
    assert after.entries[c].status == "unresolved_collision" and after.unresolved == (c,)


# --------------------------------------------------------------------------------------------------
# fix round 3: replay's second line of defence (N3), and N5


def journaled_round(tmp_path: Path):
    path = journal.initialize(tmp_path / "journal.jsonl")
    journal.append(
        path, "round_opened", {registry.ROUND_OPENED_COMMITMENT: priority_commitment(SALT)}
    )
    book, rules = Registry(), (in_family("F04"),)
    for registrations in (field(), {}, {}):
        _, run, resolution, book = step(book, registrations, rules=rules)
        journal.append(path, "collision_resolved", resolution.payload(run))
    journal.append(path, "registry_frozen", book.payload())
    records = journal.read(path)
    opened = next(r.payload for r in records if r.event_type == "round_opened")
    steps = [r.payload for r in records if r.event_type == "collision_resolved"]
    frozen = next(r.payload for r in records if r.event_type == "registry_frozen")
    return book, registry.commitment_from_round_opened(opened), steps, frozen


def test_replay_takes_the_commitment_from_round_opened(tmp_path: Path) -> None:
    book, commitment, steps, frozen = journaled_round(tmp_path)
    assert Registry().replay(steps, commitment=commitment, frozen=frozen) == book
    # a step re-resolved under another salt and that salt's own commitment
    case = Registry().case(field())
    run = review_case(case, OTHER_SALT, review=Reviewer(in_family("F04")))
    forged = resolve(
        deterministic_collisions(case.theses, case.policy, incumbents=case.settled),
        run.first,
        run.second,
        OTHER_SALT,
        case=case,
        commitment=priority_commitment(OTHER_SALT),
    ).payload(run)
    with pytest.raises(RegistryError, match="commitment is not the round's"):
        Registry().replay([json.loads(json.dumps(forged))], commitment=commitment)
    for bad in ("", "x" * 64, None):
        with pytest.raises(RegistryError, match="round_opened"):
            Registry().replay(steps, commitment=bad)  # type: ignore[arg-type]
    for opened in ({}, {registry.ROUND_OPENED_COMMITMENT: "abc"}, None):
        with pytest.raises(RegistryError, match="round_opened"):
            registry.commitment_from_round_opened(opened)  # type: ignore[arg-type]


def test_replay_refuses_edited_reviewer_evidence(tmp_path: Path) -> None:
    _, commitment, steps, _ = journaled_round(tmp_path)
    assert steps[0]["reviewers"]
    edits = []
    edited = json.loads(json.dumps(steps))
    edited[0]["reviewers"][0]["reply"] = "[]"
    edits.append(edited)
    edited = json.loads(json.dumps(steps))
    labels = edited[0]["reviewers"][1]["labels"]
    first, second = list(labels)[:2]
    labels[first], labels[second] = labels[second], labels[first]
    edits.append(edited)
    edited = json.loads(json.dumps(steps))
    reply = json.loads(edited[0]["reviewers"][0]["reply"])
    reply[0]["collide"] = not reply[0]["collide"]
    edited[0]["reviewers"][0]["reply"] = json.dumps(reply)
    edits.append(edited)
    edited = json.loads(json.dumps(steps))
    edited[0]["reviewers"] = edited[0]["reviewers"][:1]
    edits.append(edited)
    for case_number, payloads in enumerate(edits):
        with pytest.raises(RegistryError, match="does not replay"):
            Registry().replay(payloads, commitment=commitment)
        assert case_number < len(edits)


def test_replay_refuses_a_frozen_cache_that_does_not_rederive(tmp_path: Path) -> None:
    _, commitment, steps, frozen = journaled_round(tmp_path)
    edited = json.loads(json.dumps(frozen))
    row = edited["verdict_cache"][0]
    row["first"]["collide"] = not row["first"]["collide"]
    row["second"]["collide"] = row["first"]["collide"]
    row["decision"] = None
    Registry.from_payload(edited)  # decodes: from_payload trusts the chain
    with pytest.raises(RegistryError, match="does not re-derive"):
        Registry().replay(steps, commitment=commitment, frozen=edited)


def test_advance_refuses_an_inconsistent_displacement() -> None:
    """N5: an explicit error, not an assert stripped by python -O."""

    case = Registry().case(pair_0506())
    _, resolution = review_and_resolve(case, rules=(always(True),))
    (entry,) = resolution.displaced
    stray = dataclasses.replace(entry, loop=None, fallback=False, unresolved=False)
    broken = dataclasses.replace(
        resolution, outcome=dataclasses.replace(resolution.outcome, displaced=(stray,))
    )
    with pytest.raises(RegistryError, match="inconsistent"):
        Registry().advance(case, broken)


def test_an_edit_hidden_by_the_scrub_hits_the_cache() -> None:
    """What is keyed is what the reviewer sees: a path the scrub hides is not part of the key, so
    a loop step and a path-only edit ask nobody, while the stored thesis keeps its path."""

    pair = pair_0506()
    for team in pair:
        pair[team]["mechanism"] += " Notes in /work/lane/research/a.md."
    *_, resolution, book = step(Registry(), pair, rules=(always(True),))
    (loser,) = (entry.team for entry in resolution.displaced)
    assert "/work/lane/research/a.md" in book.entries[loser].thesis["mechanism"]
    loop = Reviewer(always(False))
    *_, again, _ = step(book, {}, reviewer=loop)
    assert loop.prompts == [] and [d.team for d in again.displaced] == [loser]
    moved = {**pair[loser], "mechanism": pair[loser]["mechanism"].replace("a.md", "b.md")}
    assert registry.review_digest(moved) == registry.review_digest(pair[loser])
    assert registry.thesis_digest(canonical_thesis(moved)) != registry.thesis_digest(
        canonical_thesis(pair[loser])
    )
    edit = Reviewer(always(False))
    *_, again, _ = step(book, {loser: moved}, reviewer=edit)
    assert edit.prompts == [] and [d.team for d in again.displaced] == [loser]


def test_a_seated_fallback_blocks_a_lower_changer() -> None:
    """X falls back first (higher priority); Z's new thesis copies X's standing one and is then
    blocked by it, not seated beside it."""

    w, x, z, i = POLICY.teams[:4]
    salt = next(s for s in (f"{n:02x}" * 16 for n in range(64)) if prio(s, x) > prio(s, z))
    book = Registry.of(
        {w: unique("F09", 0), x: unique("F08", 1), z: unique("F02", 2), i: unique("F14", 3)}
    )
    moves = {x: copy_of(book.theses[i]), z: copy_of(book.theses[x], "Z takes X's idea")}
    _, _, resolution, after = step(book, moves, salt)
    assert resolution.seated[x] == x + "/standing"
    entry = resolution.displacement(z)
    assert (entry.reason, entry.by, entry.fallback) == ("deterministic", (x,), True)
    assert after.theses == book.theses
    in_force_invariant(after)


# --------------------------------------------------------------------------------------------------
# fix round 4: one path (R-ONE-THESIS-PATH), printable ASCII (R-THESIS-ASCII), duplicates, scrub
# boundaries, and no review off the cap (R-NO-REVIEW-OFF-CAP)


def kit_cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    """The team kit's own CLI, as a team runs it, in a subprocess with an empty lane."""

    dirs = [tmp_path / name for name in ("data", "clock", "lane")]
    for directory in dirs:
        directory.mkdir(exist_ok=True)
    flags = ["--data", str(dirs[0]), "--clock", str(dirs[1]), "--lane", str(dirs[2])]
    return subprocess.run(
        [sys.executable, "-m", "crypto_trade.tournament.v8.kit", *flags, *args],
        capture_output=True,
        text=True,
        timeout=300,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )


def test_the_kit_and_the_registry_give_one_verdict(tmp_path: Path) -> None:
    """P1: a 600-character mechanism ending in an ellipsis is 602 characters once normalised, and
    both sides say so; one character shorter, both accept it."""

    cap = POLICY.taxonomy.mechanism_max_chars
    over = {**field()["team-05"], "mechanism": "x" * (cap - 1) + "\u2026"}
    path = tmp_path / "over.json"
    path.write_text(json.dumps(over), encoding="utf-8")
    result = kit_cli(tmp_path, "thesis", "check", str(path))
    message = f"is {cap + 2} characters once normalised"
    assert result.returncode == 3 and message in result.stdout, result.stdout + result.stderr
    with pytest.raises(RegistryError, match=message):
        Registry().case({"team-05": over})
    fits = {**over, "mechanism": "x" * (cap - 3) + "\u2026"}
    path.write_text(json.dumps(fits), encoding="utf-8")
    assert kit_cli(tmp_path, "thesis", "check", str(path)).returncode == 0
    registered = kit_cli(tmp_path, "thesis", "register", str(path))
    assert registered.returncode == 0, registered.stdout + registered.stderr
    receipt = json.loads((tmp_path / "lane" / "outbox" / "THESIS.json").read_text())
    book = Registry().case({"team-05": receipt["thesis"]})
    assert receipt["thesis"] == book.theses["team-05"] == thesis.check(fits)[0]
    payload = registry.registered_payload("team-05", fits)
    assert receipt["thesis_sha256"] == payload["thesis_sha256"]  # one digest on both sides


def test_the_kit_refuses_what_is_not_ascii_naming_the_code_point(tmp_path: Path) -> None:
    """R-THESIS-ASCII through the real CLI: a Cyrillic homoglyph and a bidi control."""

    for char in ("\u0430", "\u202e", "\u2265"):
        doc = {**field()["team-05"], "mechanism": "Funding persists " + char}
        path = tmp_path / "doc.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        result = kit_cli(tmp_path, "thesis", "check", str(path))
        code = f"U+{ord(char):04X}"
        assert result.returncode == 3 and code in result.stdout, result.stdout
        with pytest.raises(RegistryError, match=code.replace("+", r"\+")):
            Registry.of({"team-05": doc})


def test_the_kit_prints_the_canonical_tokens(tmp_path: Path) -> None:
    """P4: x squared is the token x2 on both sides."""

    doc = {
        **field()["team-05"],
        "signals": [
            {"inputs": ["funding", "funding"], "horizon": "1 week", "transform": "x\u00b2"}
        ],
    }
    path = tmp_path / "doc.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    result = kit_cli(tmp_path, "thesis", "check", str(path))
    assert result.returncode == 0 and "['funding|x2|168h']" in result.stdout, result.stdout
    assert signal_tokens(Registry.of({"team-05": doc}).theses["team-05"]) == {"funding|x2|168h"}


def test_duplicates_collapse_and_hit_the_cache() -> None:
    """P3: a repeated input or a repeated signal is the same thesis, so nothing is asked."""

    *_, resolution, book = step(Registry(), pair_0506(), rules=(always(True),))
    (loser,) = (entry.team for entry in resolution.displaced)
    doc = pair_0506()[loser]
    repeated = {**doc, "signals": [*doc["signals"], *doc["signals"]]}
    repeated["signals"][0] = {
        **repeated["signals"][0],
        "inputs": repeated["signals"][0]["inputs"] * 3,
    }
    assert canonical_thesis(repeated) == canonical_thesis(doc)
    reviewer = Reviewer(always(False))
    *_, again, _ = step(book, {loser: repeated}, reviewer=reviewer)
    assert reviewer.prompts == [] and [d.team for d in again.displaced] == [loser]


def test_the_scrub_takes_whole_tokens_only() -> None:
    """P4: "out of steam 2 weeks" keeps its horizon; a team id as its own token is still
    scrubbed."""

    theses = pair_0506()
    theses["team-05"]["mechanism"] = (
        "Crowded longs run out of steam 2 weeks after funding peaks; ask team 3 or (team-07)."
    )
    theses["team-06"]["selection_rule"] = (
        "rank by basis; see e.g.carry/rank.py, a$HOME/x/y, or /work/lane/r.py and $HOME/q/r"
    )
    text, _ = reviewer_input(theses, SALT)
    assert "run out of steam 2 weeks after funding peaks" in text
    assert "ask [team] or ([team])" in text
    assert "e.g.carry/rank.py" in text and "a$HOME/x/y" in text  # inside a token: kept
    assert "/work/lane/r.py" not in text and "$HOME/q/r" not in text


def test_pairs_with_a_flagged_team_are_never_reviewed() -> None:
    """R-NO-REVIEW-OFF-CAP: the flagged team blocks nothing and its outcome cannot change, so a
    verdict on its pairs is moot and is never asked, however the reviewers would split."""

    a, c, n = POLICY.teams[0], POLICY.teams[1], POLICY.teams[3]
    book = Registry.of({a: unique("F01", 0)})
    *_, book = step(book, {c: copy_of(book.theses[a], "c copies a")})
    book = settle(book).open_round()
    assert book.unresolved == (c,)
    case = book.case({n: unique("F01", 5)})
    assert case.off_cap == {c}
    found = deterministic_collisions(
        case.theses, case.policy, incumbents=case.settled, off_cap=case.off_cap
    )
    assert [(item.a, item.b) for item in found] == [tuple(sorted((a, n)))]
    reviewer = Reviewer(always(False))
    run, resolution = review_and_resolve(case, reviewer=reviewer)
    assert run.pairs == (tuple(sorted((a, n))),)
    assert all(c not in pair for prompt in reviewer.prompts for pair in _PAIR_LINE.findall(prompt))
    assert resolution.final and n in resolution.kept and resolution.off_cap == (c,)
    replayed = book.replay([resolution.payload(run)], commitment=priority_commitment(SALT))
    assert replayed == book.advance(case, resolution)  # replay pairs off the cap the same way
    # a flagged changer: its standing (flagged) thesis is off the cap, its new one is reviewed
    changer = book.case({c: unique("F01", 6), n: unique("F01", 5)})
    assert changer.off_cap == {c + "/standing"}
    with pytest.raises(RegistryError, match="off-cap"):
        deterministic_collisions(case.theses, incumbents=(), off_cap={c})


def test_a_raw_file_its_receipt_and_the_registry_agree(tmp_path: Path) -> None:
    """Q1 (fix round 5): ``receipt_sha256`` is the canonical digest, so the raw lane file, the
    kit's receipt and the registry all give one value."""

    raw = invisible_edits(field()["team-05"])["NFKC-equal fullwidth letter"]
    raw = {
        **raw,
        "data_used": list(reversed(raw["data_used"])),
        "mechanism": raw["mechanism"] + "  ",
    }
    path = tmp_path / "raw.json"
    path.write_text(json.dumps(raw, indent=4), encoding="utf-8")
    assert kit_cli(tmp_path, "thesis", "register", str(path)).returncode == 0
    receipt = json.loads((tmp_path / "lane" / "outbox" / "THESIS.json").read_text())
    from_raw = registry.registered_payload("team-05", raw)
    from_receipt = registry.registered_payload("team-05", receipt["thesis"])
    case = Registry().case({"team-05": raw})
    assert registry.thesis_digest(raw) != receipt["thesis_sha256"]  # the raw bytes differ
    assert (
        from_raw["receipt_sha256"]
        == from_receipt["receipt_sha256"]
        == receipt["thesis_sha256"]
        == from_raw["thesis_sha256"]
        == case.digests["team-05"]
    )
