"""Standard, stateless Responses wire adapter for the organizer-owned relay."""

from __future__ import annotations

import copy
import json
import os

from crypto_trade.tournament.v9.model_relay import (
    Credentials,
    RelayError,
    StreamProof,
    request_inventory,
)

REVISION = "DeepSeek-V4.1-Flash-1017"
ENDPOINT = "https://api.deepseek.com/responses"


def credentials():
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        raise RelayError("DEEPSEEK_API_KEY is required on the organizer host")
    return Credentials(ENDPOINT, {"Authorization": f"Bearer {key}"})


class ResponsesAdapter:
    endpoint = ENDPOINT

    def __init__(self):
        self.registry = {}
        self.offered = []

    def prime(self, body):
        self.request({**body, "max_output_tokens": body.get("max_output_tokens", 1)})
        self.offered = []

    def request(self, body):
        if (
            body.get("model") != "deepseek-flash"
            or body.get("reasoning", {}).get("effort") != "max"
        ):
            raise RelayError("DeepSeek requires deepseek-flash with explicit max")
        if body.get("previous_response_id") or body.get("conversation"):
            raise RelayError("DeepSeek requires complete conversation replay")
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
                    raise RelayError("ambiguous or unsupported DeepSeek tool")
                self.registry[wire] = dict(name=name, namespace=namespace, kind=tool["type"])
                if tool["type"] == "custom":
                    flat.append(
                        dict(
                            type="function",
                            name=wire,
                            description=tool.get("description", ""),
                            parameters=dict(
                                type="object",
                                properties=dict(input=dict(type="string")),
                                required=["input"],
                                additionalProperties=False,
                            ),
                        )
                    )
                else:
                    flat.append({**tool, "name": wire})

        collect(tools)
        self.offered = flat
        history = []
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
                item["name"] = matches[0]
                item.pop("namespace", None)
                if kind == "custom_tool_call":
                    item["type"] = "function_call"
                    item["arguments"] = json.dumps(dict(input=item.pop("input")))
            elif kind == "custom_tool_call_output":
                item["type"] = "function_call_output"
            elif kind == "reasoning":
                if item.get("encrypted_content") and not item.get("content"):
                    raise RelayError("DeepSeek cannot replay encrypted-only reasoning")
                item.pop("encrypted_content", None)
                item.pop("summary", None)
            elif kind == "message":
                # DeepSeek treats developer as user; preserve instruction authority explicitly.
                if item.get("role") == "developer":
                    item["role"] = "system"
            else:
                raise RelayError("unsupported DeepSeek history item: " + kind)
            history.append(item)
        return dict(
            model="deepseek-flash",
            instructions=body.get("instructions", ""),
            input=history,
            tools=flat,
            reasoning=dict(effort="max"),
            tool_choice=body.get("tool_choice", "auto"),
            max_output_tokens=body["max_output_tokens"],
            stream=True,
            store=False,
        )

    def restore(self, item):
        item = copy.deepcopy(item)
        if item.get("type") == "function_call":
            pin = self.registry.get(item.get("name"))
            if pin is None:
                raise RelayError("DeepSeek called an unoffered tool")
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
        """Validate the raw wire stream before translating any executable capability."""
        wire_tools = self.offered
        # StreamProof also verifies arguments and call pairing against the final raw response.
        proof = StreamProof(model="deepseek-flash", allow_tools=bool(wire_tools), tools=wire_tools)
        terminal = None
        size = 0
        for line in response.iter_lines():
            size += len(line.encode())
            if size > 32 * 1024 * 1024:
                raise RelayError("DeepSeek response exceeds its bound")
            if not line.startswith("data: "):
                continue
            if line == "data: [DONE]":
                raise RelayError("DeepSeek standard Responses has no DONE sentinel")
            event = json.loads(line[6:])
            proof.feed(event)
            if event["type"] == "response.created":
                yield "data: " + json.dumps(event)
                yield ""
            if event["type"] in ("response.completed", "response.failed", "response.incomplete"):
                if terminal is not None:
                    raise RelayError("duplicate DeepSeek terminal event")
                terminal = event
                # The outer relay retains known usage even if EOF later fails validation.
                yield from self.terminal_lines(terminal)
        if terminal is None:
            raise RelayError("DeepSeek ended without terminal usage; reservation remains unknown")

    def terminal_lines(self, terminal):
        result = copy.deepcopy(terminal["response"])
        if result.get("model") != "deepseek-flash":
            raise RelayError("DeepSeek returned a different model identity")
        result["output"] = [self.restore(item) for item in result.get("output", [])]
        if terminal["type"] == "response.completed":
            for index, item in enumerate(result["output"]):
                # Full inputs in added items require no synthetic argument deltas.
                yield "data: " + json.dumps(
                    dict(type="response.output_item.added", output_index=index, item=item)
                )
                yield ""
                yield "data: " + json.dumps(
                    dict(type="response.output_item.done", output_index=index, item=item)
                )
                yield ""
        yield "data: " + json.dumps({**terminal, "response": result})
        yield ""
