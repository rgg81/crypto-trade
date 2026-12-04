"""Probe the V36 field's model gateway with one real streaming completion.

The 2026-12-03 field collapse: a ~30-minute gateway outage made every round's first turn fail
(the relay wraps upstream failures as 503, codex retries five times, the round closes in ~50
seconds), and the runner cascaded through 33 rounds of empty lanes. This probe is the runner's
preflight: one minimal chat-completions request against the same endpoint, model and key the
field uses, asserting the stream actually starts and echoes the exact model id. Exit 0 means
"healthy enough to spend a round on"; anything else names the reason on stderr and exits 1.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ENDPOINT = "https://integrate.api.nvidia.com/v1/chat/completions"
MODEL = "z-ai/glm-5.3-flash"
TIMEOUT = 45.0


def _key():
    key = os.environ.get("NVIDIA_API_KEY", "")
    if not key:
        keyfile = Path("/home/roberto/.nvidia_api_key")
        if keyfile.is_file():
            key = keyfile.read_text().strip()
    if not key:
        print("gateway probe: no NVIDIA_API_KEY and no /home/roberto/.nvidia_api_key", file=sys.stderr)
        raise SystemExit(1)
    return key


def main() -> int:
    import httpx

    body = dict(
        model=MODEL,
        messages=[dict(role="user", content="Reply with the single word: ok")],
        max_tokens=256,
        stream=True,
        stream_options=dict(include_usage=True),
    )
    try:
        with httpx.Client(trust_env=False, timeout=TIMEOUT) as client:
            with client.stream(
                "POST",
                ENDPOINT,
                json=body,
                headers={"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"},
            ) as response:
                if response.status_code != 200:
                    print(
                        f"gateway probe: HTTP {response.status_code} from the model gateway",
                        file=sys.stderr,
                    )
                    return 1
                saw_model = None
                # Small chunks: the gateway streams tiny SSE deltas and httpx's line iterator
                # otherwise waits for a full buffer (a healthy gateway times out that way).
                buffer = b""
                for piece in response.iter_bytes(chunk_size=64):
                    buffer += piece
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        text = line.decode("utf-8", "replace").strip()
                        if not text.startswith("data:"):
                            continue
                        payload = text[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        chunk = json.loads(payload)
                        if chunk.get("error"):
                            print("gateway probe: stream reported an upstream error", file=sys.stderr)
                            return 1
                        saw_model = chunk.get("model", saw_model)
                    if saw_model is not None:
                        break
        if saw_model != MODEL:
            print(
                f"gateway probe: gateway answered with model {saw_model!r}, expected {MODEL!r}",
                file=sys.stderr,
            )
            return 1
    except Exception as error:  # any transport failure is exactly what this exists to catch
        print(f"gateway probe: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
