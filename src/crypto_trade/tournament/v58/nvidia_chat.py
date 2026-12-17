"""V58 chat-completions wire adapter for the NVIDIA NIM gateway.

The NVIDIA integrate.api.nvidia.com host serves the OpenAI chat-completions wire only
(`/v1/responses` returns 404 at the path level, probed 2026-12-02), so a team pinned to
`z-ai/glm-5.3-flash` cannot use the Alibaba Responses adapter. This adapter translates the
relay's internal Responses conversation to chat-completions and translates the streamed
`chat.completion.chunk` stream back into the synthetic Responses events the relay and the
pinned runtime already validate.

Probed against the live gateway on 2026-12-02:

    model id                z-ai/glm-5.3-flash (echoed exactly in every chunk)
    reasoning effort        `reasoning_effort: "max"` accepted; reasoning arrives as
                            `delta.reasoning_content` text deltas before the answer
    usage                   requires `stream_options: {"include_usage": true}`; a final
                            chunk carries prompt/completion/total tokens
    tools                   OpenAI nested `{"type": "function", "function": {...}}` and the
                            NVIDIA flat `{"type": "function", "name": ...}` form are both
                            accepted; tool calls stream as `delta.tool_calls[i]` with
                            id/function.name/function.arguments fragments
Probed 2026-12-05:
    mistralai/mistral-large-4-1t-a52b   same `delta.reasoning_content` reasoning shape, but
                            `reasoning_effort` is rejected with HTTP 400 — the family flag
                            `wire_reasoning_effort` omits the field for it
"""

from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path

from crypto_trade.tournament.v9.model_relay import (
    Credentials,
    RelayError,
    request_inventory,
)

from . import models as model_families

CHAT_ENDPOINT = "https://integrate.api.nvidia.com/v1/chat/completions"
# The NVIDIA NIM endpoint rejects the flat tool form with HTTP 400 "missing field
# `function`" (probed 2026-12-02) and requires the OpenAI nested form.
TOOLS_FLAT = False

# Custom (free-text) tools do not exist on the chat-completions wire; every prior edition
# wraps them as a function taking one string parameter and unwraps on restore.
_CUSTOM_SCHEMA = dict(
    type="object",
    properties=dict(input=dict(type="string")),
    required=["input"],
    additionalProperties=False,
)


def credentials():
    key = os.environ.get("NVIDIA_API_KEY")
    if not key:
        keyfile = Path("/home/roberto/.nvidia_api_key")
        if keyfile.is_file():
            key = keyfile.read_text().strip()
    if not key:
        raise RelayError("NVIDIA_API_KEY is required on the organizer host")
    return Credentials(CHAT_ENDPOINT, {"Authorization": f"Bearer {key}"})


def _tool_payload(name, description, parameters):
    if TOOLS_FLAT:
        return dict(type="function", name=name, description=description, parameters=parameters)
    return dict(
        type="function",
        function=dict(name=name, description=description, parameters=parameters),
    )


class NvidiaChatAdapter:
    """Responses conversation in, chat-completions request out, Responses events back."""

    endpoint = CHAT_ENDPOINT

    def __init__(self, family=None):
        self.family = family if family is not None else model_families.DEFAULT
        self.registry = {}
        self.offered = []

    def prime(self, body):
        self.request({**body, "max_output_tokens": body.get("max_output_tokens", 1)})
        self.offered = []

    def request(self, body):
        if (
            body.get("model") != self.family.model
            or body.get("reasoning", {}).get("effort") != "max"
        ):
            raise RelayError(
                f"{self.family.key} requires {self.family.model} with explicit max"
            )
        if body.get("previous_response_id") or body.get("conversation"):
            raise RelayError("chat-completions requires complete conversation replay")
        tools, _ = request_inventory(body)
        flat = []
        if tools:
            self.registry = {}

        def collect(values, namespace=None):
            for tool in values:
                if tool["type"] == "namespace":
                    collect(tool["tools"], tool["name"])
                    continue
                name = tool["name"]
                wire = (namespace + "__" if namespace else "") + name
                if wire in self.registry or tool["type"] not in ("function", "custom"):
                    raise RelayError("ambiguous or unsupported chat-completions tool")
                self.registry[wire] = dict(name=name, namespace=namespace, kind=tool["type"])
                if tool["type"] == "custom":
                    flat.append(
                        _tool_payload(wire, tool.get("description", ""), _CUSTOM_SCHEMA)
                    )
                else:
                    flat.append(
                        _tool_payload(
                            wire, tool.get("description", ""), tool.get("parameters", {})
                        )
                    )

        collect(tools)
        self.offered = flat
        messages = []
        instructions = body.get("instructions", "")
        if instructions:
            messages.append(dict(role="system", content=instructions))
        for original in body.get("input", []):
            item = copy.deepcopy(original)
            kind = item.get("type", "message")
            if kind == "additional_tools":
                continue
            if kind in ("function_call", "custom_tool_call"):
                matches = [
                    wire
                    for wire, pin in self.registry.items()
                    if pin["name"] == item.get("name") and pin["namespace"] == item.get("namespace")
                ]
                if len(matches) != 1:
                    raise RelayError("historical call is outside the frozen inventory")
                arguments = item.get("arguments", "")
                if kind == "custom_tool_call":
                    arguments = json.dumps(dict(input=item.pop("input")))
                messages.append(
                    dict(
                        role="assistant",
                        content=None,
                        tool_calls=[
                            dict(
                                id=item.get("call_id", ""),
                                type="function",
                                function=dict(name=matches[0], arguments=arguments),
                            )
                        ],
                    )
                )
            elif kind in ("custom_tool_call_output", "function_call_output"):
                messages.append(
                    dict(
                        role="tool",
                        tool_call_id=item.get("call_id", ""),
                        content=item.get("output", ""),
                    )
                )
            elif kind == "reasoning":
                # The chat wire does not replay model reasoning; GLM re-reasons from the
                # visible conversation, which is the standard chat-completions continuation.
                continue
            elif kind == "message":
                role = item.get("role", "user")
                if role == "developer":
                    # The chat wire rejects a system message that follows a tool result
                    # (the relay appends its resource-counter note at the end of the
                    # input, right after the latest tool output), so such notes are
                    # replayed as user messages once any tool message exists.
                    role = (
                        "system"
                        if not any(m.get("role") == "tool" for m in messages)
                        else "user"
                    )
                parts = []
                content = item.get("content")
                if isinstance(content, list):
                    for part in content:
                        text = part.get("text") if isinstance(part, dict) else None
                        if isinstance(text, str):
                            parts.append(text)
                elif isinstance(content, str):
                    parts.append(content)
                messages.append(dict(role=role, content="\n".join(parts)))
            else:
                raise RelayError("unsupported chat-completions history item: " + kind)
        wire = dict(
            model=self.family.model,
            messages=messages,
            max_tokens=body.get("max_output_tokens", 32768),
            stream=True,
            stream_options=dict(include_usage=True),
        )
        if self.family.wire_reasoning_effort:
            # Some NVIDIA-hosted families answer HTTP 400 to this field (probed 2026-12-05
            # with mistral-large-4-1t-a52b); their reasoning still streams as
            # delta.reasoning_content, so the field is simply omitted for them.
            wire["reasoning_effort"] = "max"
        if flat:
            wire["tools"] = flat
            wire["tool_choice"] = body.get("tool_choice", "auto")
        elif body.get("tool_choice") not in (None, "auto"):
            # A pinned no-tool request (compaction) must not silently regain tool authority.
            if body["tool_choice"] != "none":
                raise RelayError("chat-completions tool choice requires an offered inventory")
        return wire

    def restore(self, item):
        item = copy.deepcopy(item)
        if item.get("type") == "function_call":
            pin = self.registry.get(item.get("name"))
            if pin is None:
                raise RelayError("chat-completions called an unoffered tool")
            item["name"] = pin["name"]
            if pin["namespace"]:
                item["namespace"] = pin["namespace"]
            if pin["kind"] == "custom":
                args = json.loads(item.pop("arguments"))
                if set(args) != {"input"} or not isinstance(args["input"], str):
                    raise RelayError("invalid custom tool input")
                item.update(type="custom_tool_call", input=args["input"])
        return item

    def lines(self, response):
        """Consume the chat stream, then yield the synthetic Responses event sequence.

        The raw wire here is chat-completions, not Responses; its structure is validated
        in the accumulation below (model identity, finish reason, usage, complete calls).
        The authoritative Responses-side validation is the outer relay's StreamProof over
        the synthetic events yielded here.
        """
        response_id, observed_model, finish = None, None, None
        content_parts, usage = [], None
        tool_calls: dict[int, dict[str, str]] = {}
        size = 0
        for line in response.iter_lines():
            size += len(line.encode())
            if size > 32 * 1024 * 1024:
                raise RelayError("chat-completions response exceeds its bound")
            if not line.startswith("data:"):
                continue
            payload = line[5:].lstrip()
            if not payload or payload == "[DONE]":
                continue
            chunk = json.loads(payload)
            if chunk.get("error"):
                raise RelayError("chat-completions stream reported an upstream error")
            observed_model = chunk.get("model", observed_model)
            if observed_model is not None and observed_model != self.family.model:
                raise RelayError(
                    f"{self.family.key} returned a different model identity: {observed_model}"
                )
            if chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices", []):
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content_parts.append(delta["content"])
                for fragment in delta.get("tool_calls") or []:
                    index = fragment.get("index", 0)
                    slot = tool_calls.setdefault(
                        index, dict(id="", name="", arguments="")
                    )
                    if fragment.get("id"):
                        slot["id"] = fragment["id"]
                    function = fragment.get("function") or {}
                    if function.get("name"):
                        slot["name"] += function["name"]
                    if function.get("arguments"):
                        slot["arguments"] += function["arguments"]
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
        if observed_model is None:
            raise RelayError("chat-completions stream carried no model identity")
        if finish not in ("stop", "tool_calls"):
            raise RelayError(
                "chat-completions ended without a completed finish reason: " + str(finish)
            )
        if not isinstance(usage, dict) or any(
            type(usage.get(key)) is not int
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        ):
            raise RelayError("chat-completions stream omitted actual usage")
        output = []
        content = "".join(content_parts)
        if content or not tool_calls:
            output.append(
                dict(
                    type="message",
                    id="msg_chat_0",
                    role="assistant",
                    status="completed",
                    content=[dict(type="output_text", text=content)],
                )
            )
        for index in sorted(tool_calls):
            slot = tool_calls[index]
            if not slot["id"] or not slot["name"]:
                raise RelayError("chat-completions streamed an incomplete tool call")
            output.append(
                self.restore(
                    dict(
                        type="function_call",
                        id=f"fc_chat_{index}",
                        call_id=slot["id"],
                        name=slot["name"],
                        arguments=slot["arguments"],
                        status="completed",
                    )
                )
            )
        result = dict(
            id=response_id or "chat-" + str(int(time.time() * 1000)),
            object="response",
            created_at=int(time.time()),
            status="completed",
            model=self.family.model,
            reasoning=dict(effort="max"),
            output=output,
            usage=dict(
                input_tokens=usage["prompt_tokens"],
                output_tokens=usage["completion_tokens"],
                total_tokens=usage["total_tokens"],
            ),
        )
        yield "data: " + json.dumps(
            dict(
                type="response.created",
                response={**result, "status": "in_progress", "output": []},
            )
        )
        yield ""
        for index, item in enumerate(result["output"]):
            yield "data: " + json.dumps(
                dict(type="response.output_item.added", output_index=index, item=item)
            )
            yield ""
            yield "data: " + json.dumps(
                dict(type="response.output_item.done", output_index=index, item=item)
            )
            yield ""
        yield "data: " + json.dumps(dict(type="response.completed", response=result))
        yield ""
