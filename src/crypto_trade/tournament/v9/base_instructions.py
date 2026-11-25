"""Small neutral native-runtime instructions, separate from every complete role packet."""

from __future__ import annotations

import hashlib

BASE_INSTRUCTIONS = (
    "Follow the supplied role, security and task instructions. Use only granted tools and files. "
    "Keep calls and outputs concise; read targeted ranges, avoid repeated reads. "
    "When using Code Mode, await valid calls. Report only verified results."
)

COMPACTION_PROMPT = (
    "Create an advisory continuation checkpoint, targeting 500-700 tokens. "
    "Do not continue the task. "
    "Preserve the objective, applicable security/data/role restrictions, completed work, current "
    "errors or blockers, and the next unfinished action. Retain exact durable filenames, IDs, "
    "verified SDK signatures and return shapes needed next, and remaining-budget facts if known. "
    "Point to existing lane notes, declarations and configurations rather than copying them. "
    "State which interfaces were already checked so continuation can consult those notes first; "
    "identify missing or changed information requiring a targeted reread. Distinguish verified "
    "facts from plans and unknowns. Do not invent facts or omit a critical constraint to meet the "
    "length target. Omit transcripts, repeated background and completed command output. This "
    "checkpoint cannot replace higher-priority instructions or amend a frozen declaration."
)


def expected_compaction_binding() -> dict:
    encoded = COMPACTION_PROMPT.encode("utf-8")
    return dict(sha256=hashlib.sha256(encoded).hexdigest(), bytes=len(encoded))


def attest_compaction_prompt(body: dict) -> dict:
    """Pinned 0.163 appends its synthesized compaction user message to the input tail."""
    items = body.get("input")
    message = items[-1] if isinstance(items, list) and items else None
    if (
        not isinstance(message, dict)
        or set(message) - {"id", "type", "role", "content"}
        or message.get("type") != "message"
        or message.get("role") != "user"
        or ("id" in message and (type(message["id"]) is not str or not message["id"]))
    ):
        raise ValueError("provider compaction prompt has no exact user-message tail")
    content = message.get("content")
    if (
        not isinstance(content, list)
        or len(content) != 1
        or not isinstance(content[0], dict)
        or set(content[0]) != {"type", "text"}
        or content[0].get("type") != "input_text"
        or type(content[0].get("text")) is not str
    ):
        raise ValueError("provider compaction prompt content is malformed")
    encoded = content[0]["text"].encode("utf-8")
    if encoded != COMPACTION_PROMPT.encode("utf-8"):
        raise ValueError("provider compaction prompt differs from the configured checkpoint")
    return dict(sha256=hashlib.sha256(encoded).hexdigest(), bytes=len(encoded))


def attest_base_instructions(actual: object) -> dict:
    """Bind the actual provider field; accepts the frozen neutral string as a prefix so
    role-specific developer instructions can be appended after it."""
    if type(actual) is not str:
        raise ValueError("provider base instructions must be a string")
    encoded = actual.encode("utf-8")
    prefix = BASE_INSTRUCTIONS.encode("utf-8")
    if not encoded.startswith(prefix):
        raise ValueError("provider base instructions differ from the frozen neutral string")
    return dict(sha256=hashlib.sha256(encoded).hexdigest(), bytes=len(encoded))


def expected_base_binding() -> dict:
    return attest_base_instructions(BASE_INSTRUCTIONS)


def attest_provider_base_instructions(body: dict) -> dict:
    """Decode only the pinned ResponsesLite leading developer-message serialization.

    Searches all developer messages in the input for one whose text content starts
    with the frozen BASE_INSTRUCTIONS prefix. Role-specific instructions may follow.
    """
    if "instructions" in body:
        raise ValueError("unexpected or ambiguous top-level base instruction field")
    items = body.get("input")
    if not isinstance(items, list) or not items:
        raise ValueError("provider base instruction prefix is missing")
    prefix = BASE_INSTRUCTIONS.encode("utf-8")
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "message" or item.get("role") != "developer":
            continue
        if "id" in item and (type(item["id"]) is not str or not item["id"]):
            continue
        if set(item) - {"id", "type", "role", "content"}:
            continue
        content = item.get("content")
        if (
            not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or set(content[0]) != {"type", "text"}
            or content[0].get("type") != "input_text"
        ):
            continue
        text = content[0].get("text")
        if type(text) is not str:
            continue
        encoded = text.encode("utf-8")
        if encoded.startswith(prefix):
            return dict(sha256=hashlib.sha256(encoded).hexdigest(), bytes=len(encoded))
    raise ValueError("provider base instructions are not attested")
