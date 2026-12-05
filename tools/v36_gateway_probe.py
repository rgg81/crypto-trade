"""Probe the V36 field's model gateway with real streaming completions.

The 2026-12-03 field collapse: a window in which every round's first turn failed (the relay wraps
upstream failures as 503, codex retries five times, the round closes in ~50 seconds), and the
runner cascaded through 33 rounds of empty lanes. This probe is the runner's preflight: minimal
chat-completions requests against the same endpoint, model and key the field uses, asserting the
stream actually starts and echoes the exact model id. Roberto's standing instruction is to retry
repeatedly rather than treat the gateway as down, so one probe invocation makes up to
ATTEMPTS tries (short pause between them) and only reports failure when all of them fail. Exit 0
means "healthy enough to spend a round on"; anything else names the last reason on stderr and
exits 1.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ENDPOINT = "https://integrate.api.nvidia.com/v1/chat/completions"
MODEL = "z-ai/glm-5.3-flash"
TIMEOUT = 45.0
ATTEMPTS = 3
PAUSE_SECONDS = 5.0


def _probe_model(argv):
    """The model the next round will actually call: release roster entry for the team.

    Usage: v36_gateway_probe.py [release-path team]  — with both, the model is resolved from
    the release's frozen roster so a mid-field model switch is probed with the right id.
    """
    if len(argv) >= 3:
        release = json.loads((Path(argv[1]) / "release.json").read_text())
        team = argv[2]
        for assignment in release["design"]["roster"]["assignments"]:
            if assignment["team"] == team:
                return assignment["model"]
        raise SystemExit(f"gateway probe: {team} is not in the release roster")
    return MODEL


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


def _attempt(client, headers, body, model) -> int:
    """One streaming attempt. Returns 0 (healthy) or 1 (failed; the reason is on stderr)."""
    with client.stream("POST", ENDPOINT, json=body, headers=headers) as response:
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
    if saw_model != model:
        print(
            f"gateway probe: gateway answered with model {saw_model!r}, expected {model!r}",
            file=sys.stderr,
        )
        return 1
    return 0


def main() -> int:
    import httpx

    model = _probe_model(sys.argv)
    body = dict(
        model=model,
        messages=[dict(role="user", content="Reply with the single word: ok")],
        max_tokens=256,
        stream=True,
        stream_options=dict(include_usage=True),
    )
    headers = {"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"}
    last_error = "no attempt was made"
    try:
        with httpx.Client(trust_env=False, timeout=TIMEOUT) as client:
            for attempt in range(1, ATTEMPTS + 1):
                try:
                    if _attempt(client, headers, body, model) == 0:
                        if attempt > 1:
                            print(f"gateway probe: healthy on attempt {attempt}", file=sys.stderr)
                        return 0
                except Exception as error:
                    # Any transport failure is exactly what this exists to catch.
                    last_error = f"{type(error).__name__}: {error}"
                    print(
                        f"gateway probe: attempt {attempt}/{ATTEMPTS} failed: {last_error}",
                        file=sys.stderr,
                    )
                if attempt < ATTEMPTS:
                    time.sleep(PAUSE_SECONDS)
    except Exception as error:
        last_error = f"{type(error).__name__}: {error}"
        print(f"gateway probe: {last_error}", file=sys.stderr)
    print(f"gateway probe: all {ATTEMPTS} attempts failed ({last_error})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
