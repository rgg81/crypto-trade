"""The NVIDIA chat-completions wire adapter must translate losslessly in both directions."""

from __future__ import annotations

import json

import pytest

from crypto_trade.tournament.v56 import models as v56_models
from crypto_trade.tournament.v56.nvidia_chat import NvidiaChatAdapter, credentials


def _responses_body(**overrides):
    body = dict(
        model=v56_models.for_model("z-ai/glm-5.3-flash").model,
        reasoning={"effort": "max"},
        instructions="Base instructions.",
        input=[
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "be careful"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "run it"}]},
        ],
        tools=[
            {
                "type": "namespace",
                "name": "functions",
                "tools": [
                    {
                        "type": "function",
                        "name": "exec_command",
                        "description": "Run a command",
                        "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
                    }
                ],
            }
        ],
        tool_choice="auto",
        max_output_tokens=4096,
        stream=True,
        store=False,
    )
    body.update(overrides)
    return body


def test_request_converts_messages_tools_and_instructions():
    adapter = NvidiaChatAdapter(family=v56_models.BY_KEY["zai"])
    wire = adapter.request(_responses_body())
    assert wire["model"] == "z-ai/glm-5.3-flash"
    assert wire["reasoning_effort"] == "max"
    assert wire["max_tokens"] == 4096
    assert wire["stream"] is True and wire["stream_options"] == {"include_usage": True}
    # instructions become the leading system message; developer joins it as its own message
    assert wire["messages"][0] == {"role": "system", "content": "Base instructions."}
    assert wire["messages"][1]["role"] == "system"
    assert wire["messages"][2]["role"] == "user"
    # namespace-wrapped Responses tools flatten to the OpenAI nested chat form
    assert wire["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "functions__exec_command",
                "description": "Run a command",
                "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
            },
        }
    ]


def test_request_rejects_wrong_model_or_effort():
    adapter = NvidiaChatAdapter(family=v56_models.BY_KEY["zai"])
    with pytest.raises(Exception):
        adapter.request(_responses_body(model="glm-5.3"))
    with pytest.raises(Exception):
        adapter.request(_responses_body(reasoning={"effort": "high"}))


def test_history_tool_replay_roundtrip():
    adapter = NvidiaChatAdapter(family=v56_models.BY_KEY["zai"])
    adapter.request(_responses_body())
    wire = adapter.request(
        _responses_body(
            input=[
                *_responses_body()["input"],
                {
                    "type": "function_call",
                    "call_id": "call-1",
                    "name": "exec_command",
                    "namespace": "functions",
                    "arguments": '{"cmd": "echo hi"}',
                },
                {"type": "function_call_output", "call_id": "call-1", "output": "hi"},
            ]
        )
    )
    assistant = wire["messages"][-2]
    assert assistant["role"] == "assistant"
    assert assistant["tool_calls"][0]["function"]["name"] == "functions__exec_command"
    assert assistant["tool_calls"][0]["id"] == "call-1"
    tool_result = wire["messages"][-1]
    assert tool_result == {"role": "tool", "tool_call_id": "call-1", "content": "hi"}


def test_developer_note_after_tool_result_becomes_user():
    # The relay appends its resource-counter developer note at the END of the input,
    # right after a tool output; the chat wire rejects a system message after a tool
    # result (HTTP 400 "Invalid request"), so the note must replay as user there.
    adapter = NvidiaChatAdapter(family=v56_models.BY_KEY["zai"])
    adapter.request(_responses_body())
    wire = adapter.request(
        _responses_body(
            input=[
                *_responses_body()["input"],
                {
                    "type": "function_call",
                    "call_id": "call-1",
                    "name": "exec_command",
                    "namespace": "functions",
                    "arguments": '{"cmd": "echo hi"}',
                },
                {"type": "function_call_output", "call_id": "call-1", "output": "hi"},
                {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "Informational own shared tokens"}],
                },
            ]
        )
    )
    roles = [m["role"] for m in wire["messages"]]
    assert roles[-1] == "user"
    tool_indexes = [i for i, r in enumerate(roles) if r == "tool"]
    assert all(roles[i] != "system" for i in range(min(tool_indexes), len(roles)))


class _FakeResponse:
    def __init__(self, chunks):
        self._chunks = chunks

    def iter_lines(self):
        for chunk in self._chunks:
            yield "data: " + json.dumps(chunk)
        yield "data: [DONE]"


def _chat_stream():
    call = {
        "index": 0,
        "id": "call-1",
        "type": "function",
        "function": {"name": "functions__exec_command", "arguments": '{"cmd": "echo hi"}'},
    }
    return [
        {"id": "chatcmpl-1", "model": "z-ai/glm-5.3-flash", "choices": [{"delta": {}}]},
        {
            "id": "chatcmpl-1",
            "model": "z-ai/glm-5.3-flash",
            "choices": [{"delta": {"reasoning_content": "thinking"}, "index": 0}],
        },
        {
            "id": "chatcmpl-1",
            "model": "z-ai/glm-5.3-flash",
            "choices": [{"delta": {"tool_calls": [call]}, "index": 0}],
        },
        {
            "id": "chatcmpl-1",
            "model": "z-ai/glm-5.3-flash",
            "choices": [{"delta": {}, "finish_reason": "tool_calls", "index": 0}],
        },
        {
            "id": "chatcmpl-1",
            "model": "z-ai/glm-5.3-flash",
            "choices": [],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    ]


def test_lines_translate_to_responses_events_with_namespace_restored():
    adapter = NvidiaChatAdapter(family=v56_models.BY_KEY["zai"])
    adapter.request(_responses_body())
    events = []
    for line in adapter.lines(_FakeResponse(_chat_stream())):
        if line.startswith("data: ") and "[DONE]" not in line:
            events.append(json.loads(line[6:]))
    kinds = [event["type"] for event in events]
    assert kinds[0] == "response.created"
    assert kinds.count("response.output_item.added") == kinds.count("response.output_item.done") == 1
    completed = events[-1]
    assert completed["type"] == "response.completed"
    result = completed["response"]
    assert result["model"] == "z-ai/glm-5.3-flash"
    assert result["usage"] == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    call_items = [item for item in result["output"] if item["type"] == "function_call"]
    assert len(call_items) == 1
    assert call_items[0]["name"] == "exec_command"
    assert call_items[0]["namespace"] == "functions"
    assert call_items[0]["arguments"] == '{"cmd": "echo hi"}'


def test_lines_require_usage_and_a_known_finish():
    adapter = NvidiaChatAdapter(family=v56_models.BY_KEY["zai"])
    adapter.request(_responses_body())
    no_usage = [chunk for chunk in _chat_stream() if not chunk.get("usage")]
    with pytest.raises(Exception):
        list(adapter.lines(_FakeResponse(no_usage)))
    with pytest.raises(Exception):
        list(adapter.lines(_FakeResponse([*_chat_stream()[:-2],
            {"id": "c", "model": "z-ai/glm-5.3-flash",
             "choices": [{"delta": {}, "finish_reason": "length", "index": 0}]},
            _chat_stream()[-1]])))


def test_credentials_prefer_env_and_accept_the_keyfile(tmp_path, monkeypatch):
    keyfile = tmp_path / "nvidia_api_key"
    keyfile.write_text("file-key")
    monkeypatch.setattr(
        "crypto_trade.tournament.v56.nvidia_chat.Path",
        lambda p: keyfile if str(p) == "/home/roberto/.nvidia_api_key" else __import__("pathlib").Path(p),
    )
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    assert credentials().headers["Authorization"] == "Bearer file-key"
    monkeypatch.setenv("NVIDIA_API_KEY", "env-key")
    assert credentials().headers["Authorization"] == "Bearer env-key"
