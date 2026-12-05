"""The V36 model families and the gateways that serve them.

V14 ran a single model per edition, and the adapter, the prompt, the relay and the review path all
read one global `MODEL`. V36 compares families inside one edition, so the family a team runs
must travel with the team. This module is the single place that says what each family is.

The Alibaba token-plan gateway (Responses wire, probed 2026-11-20):

    deepseek-v4.1-flash-1017   reasoning in `content` items, `summary` empty
    qwen4-max                  reasoning in `content` items, `summary` empty
    glm-5.3                    reasoning in `summary`, `content` null

The NVIDIA NIM gateway (chat-completions wire, probed 2026-12-02; `/v1/responses` is 404 at
the path level on that host, so it is served by v36/nvidia_chat.py instead):

    z-ai/glm-5.3-flash         reasoning as `reasoning_content` deltas, `reasoning_effort:
                               "max"` accepted, usage requires include_usage stream option

The shape difference is why the adapter must not assume one place to find a model's reasoning.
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
    provider: str = "alibaba"  # selects the gateway and the wire adapter
    # The NVIDIA chat-completions host rejects `reasoning_effort` for some families with
    # HTTP 400 (probed 2026-12-05: mistral-large-4-1t-a52b); those must not send the field.
    wire_reasoning_effort: bool = True

    def __post_init__(self):
        if self.reasoning_in not in ("content", "summary"):
            raise ValueError("a model family must declare where its reasoning is returned")
        if self.provider not in ("alibaba", "nvidia"):
            raise ValueError("a model family must declare a served gateway")
        if self.teams < 0:
            raise ValueError("a family must not declare a negative team count")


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
    Family(
        key="zai",
        model="z-ai/glm-5.3-flash",
        revision="GLM-5.3-Flash",
        # Unused on the chat-completions wire: reasoning arrives as reasoning_content deltas.
        reasoning_in="summary",
        teams=12,
        provider="nvidia",
    ),
    Family(
        key="mistral",
        model="mistralai/mistral-large-4-1t-a52b",
        revision="Mistral-Large-4-1T-A52B",
        # Unused on the chat-completions wire: reasoning arrives as reasoning_content deltas.
        reasoning_in="summary",
        # Zero draft teams: the live roster pins this family explicitly for pending teams
        # after the NVIDIA edge retired the GLM family (HTTP 410, probed 2026-12-05).
        teams=0,
        provider="nvidia",
        # Probed 2026-12-05: this model answers 400 to `reasoning_effort`; reasoning streams
        # as reasoning_content deltas without the field.
        wire_reasoning_effort=False,
    ),
)

BY_KEY = {family.key: family for family in FAMILIES}
BY_MODEL = {family.model: family for family in FAMILIES}
# The field runs one family for all twelve teams; the reviewer identity follows DEFAULT.
DEFAULT = BY_KEY["zai"]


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
    """A draft assignment in a fixed order so the field is reproducible.

    Team numbering is deliberately interleaved by family block in family order: the first
    four teams DeepSeek, the next four Qwen, the next four GLM, the last twelve z-ai. A model
    family that fails for an operational reason takes a contiguous block with it, which is
    easier to see in the record than a scrambled assignment. The live field pins its explicit
    roster in design.json; this helper only drafts.
    """
    assignments = []
    index = 1
    for family in FAMILIES:
        for _ in range(family.teams):
            assignments.append(
                dict(
                    team=f"team-{index:02d}",
                    provider=family.provider,
                    model=family.model,
                    reasoning_effort="max",
                    transport="codex",
                )
            )
            index += 1
    return assignments


def total_teams():
    return sum(family.teams for family in FAMILIES)