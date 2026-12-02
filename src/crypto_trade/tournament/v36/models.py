"""The V36 model families, as served by the Alibaba token-plan gateway.

V14 ran a single model per edition, and the adapter, the prompt, the relay and the review path all
read one global `MODEL`. V36 compares three families inside one edition, so the family a team runs
must travel with the team. This module is the single place that says what each family is.

Probed against the live gateway on 2026-11-20 with the Responses wire format:

    deepseek-v4.1-flash-1017   reasoning in `content` items, `summary` empty
    qwen4-max                  reasoning in `content` items, `summary` empty
    glm-5.3                    reasoning in `summary`, `content` null

All three accept `reasoning: {"effort": "max"}` and return a Responses object. The shape difference
is why the adapter must not assume one place to find a model's reasoning.
"""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class Family:
    """One model family: identity, wire model id, and where its reasoning lives."""

    key: str
    model: str
    revision: str
    reasoning_in: str  # "content" or "summary"
    teams: int

    def __post_init__(self):
        if self.reasoning_in not in ("content", "summary"):
            raise ValueError("a model family must declare where its reasoning is returned")
        if self.teams < 1:
            raise ValueError("a family must be assigned at least one team")


FAMILIES = (
    Family(
        key="deepseek",
        model="deepseek-v4.1-flash-1017",
        revision="DeepSeek-V4.1-Flash-1017",
        reasoning_in="content",
        teams=4,
    ),
    Family(
        key="qwen",
        model="qwen4-max",
        revision="Qwen4-Max",
        reasoning_in="content",
        teams=4,
    ),
    Family(
        key="glm",
        model="glm-5.3",
        revision="GLM-5.3",
        reasoning_in="summary",
        teams=4,
    ),
)

BY_KEY = {family.key: family for family in FAMILIES}
BY_MODEL = {family.model: family for family in FAMILIES}
# The field runs one family for all twelve teams; the reviewer identity follows DEFAULT.
DEFAULT = BY_KEY["glm"]


def family(key):
    try:
        return BY_KEY[key]
    except KeyError:
        raise ValueError(f"unknown V36 model family: {key}") from None


def for_model(model):
    try:
        return BY_MODEL[model]
    except KeyError:
        raise ValueError(f"{model} is not one of the V36 model families") from None


def roster_assignments():
    """Twelve teams, four per family, in a fixed order so the field is reproducible.

    Team numbering is deliberately interleaved by family block: teams 01-04 DeepSeek, 05-08 Qwen,
    09-12 GLM. A model family that fails for an operational reason takes a contiguous block with
    it, which is easier to see in the record than a scrambled assignment.
    """
    assignments = []
    index = 1
    for family in FAMILIES:
        for _ in range(family.teams):
            assignments.append(
                dict(
                    team=f"team-{index:02d}",
                    provider="alibaba",
                    model=family.model,
                    reasoning_effort="max",
                    transport="codex",
                )
            )
            index += 1
    return assignments


def total_teams():
    return sum(family.teams for family in FAMILIES)