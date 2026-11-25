"""Probe each V16 family through the real adapter, not raw curl.

Exercises request() translation, the SSE stream and StreamProof's terminal validation - the path the
jail actually uses. Prints the model identity the gateway echoed and the text it produced.
"""

import json
import os
import sys

import requests

sys.path.insert(0, "src")

from crypto_trade.tournament.v16 import models
from crypto_trade.tournament.v16.deepseek import ResponsesAdapter, credentials


class Decoded:
    """The relay consumes str lines; requests yields bytes unless told otherwise."""

    def __init__(self, response):
        self.response = response

    def iter_lines(self):
        return self.response.iter_lines(decode_unicode=True)


def ask(family, text):
    adapter = ResponsesAdapter(family)
    body = {
        "model": family.model,
        "reasoning": {"effort": "max"},
        "instructions": "You are a terse assistant.",
        "input": [{"type": "message", "role": "user", "content": text}],
        "tools": [],
        "max_output_tokens": 256,
    }
    wire = adapter.request(body)
    creds = credentials()
    response = requests.post(
        creds.endpoint,
        headers={**creds.headers, "Content-Type": "application/json"},
        json=wire,
        stream=True,
        timeout=180,
    )
    terminal = None
    for line in adapter.lines(Decoded(response)):
        if not line.startswith("data: "):
            continue
        event = json.loads(line[6:])
        if event.get("type") in ("response.completed", "response.failed", "response.incomplete"):
            terminal = event
    if terminal is None:
        return None, None, "no terminal event"
    result = terminal["response"]
    text_out = []
    for item in result.get("output", []):
        if item.get("type") == "message":
            for part in item.get("content", []) or []:
                if part.get("type") == "output_text":
                    text_out.append(part.get("text", ""))
    return result.get("model"), " ".join(text_out).strip(), terminal["type"]


for family in models.FAMILIES:
    try:
        echoed, text, kind = ask(family, "Reply with exactly: OK")
        ok = echoed == family.model and kind == "response.completed"
        print(f"{family.key:9} model={echoed!s:28} terminal={kind:20} text={text[:40]!r} {'OK' if ok else 'MISMATCH'}")
    except Exception as exc:
        print(f"{family.key:9} FAILED: {type(exc).__name__}: {str(exc)[:160]}")