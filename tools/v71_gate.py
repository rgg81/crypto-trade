"""The organizer's side of a team's only way out: plain chat with one model, and nothing else.

The model's provider can search the web if a request asks for it, and so could show prices from the
hidden dates. ``clean`` therefore keeps only the options of a plain chat. The team never holds the
key: it is added here.
"""

from __future__ import annotations

import http.client
import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler

PATH = "/compatible-mode/v1/chat/completions"
PLAIN = frozenset(
    "messages stream stream_options tools tool_choice parallel_tool_calls max_tokens stop seed "
    "max_completion_tokens temperature top_p enable_thinking preserve_thinking thinking_budget "
    "reasoning_effort response_format".split()
)
SILENCE = 900  # seconds without a byte from the model


def clean(body: dict, model: str) -> tuple[dict, set[str]]:
    """The request as it may leave, and what was taken out of it."""

    removed = set(body) - PLAIN - {"model"}
    kept = {name: value for name, value in body.items() if name in PLAIN} | {"model": model}
    if body.get("model") != model:
        removed.add(f"model {body.get('model')}")
    if any(tool.get("type") != "function" for tool in kept.get("tools") or []):
        removed.add("tools that are not functions")
        kept["tools"] = [tool for tool in kept["tools"] if tool.get("type") == "function"]
    messages = []
    for message in kept.get("messages") or []:
        parts = message.get("content")
        if isinstance(parts, list):  # a picture or file would be fetched from its address
            texts = [part for part in parts if part.get("type") == "text"]
            if len(texts) < len(parts):
                removed.add("message parts that are not text")
            message = message | {"content": texts}
        messages.append(message)
    return kept | {"messages": messages}, removed


class _Chat(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def refuse(self, what: str):
        self.server.refused.append(what)
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_CONNECT(self):
        self.refuse(self.path)

    def do_GET(self):
        self.refuse(self.path)

    def do_POST(self):
        self.close_connection = True
        sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.removeprefix(f"http://{self.server.host}") != PATH:
            return self.refuse(self.path)
        try:
            body, removed = clean(json.loads(sent), self.server.model)
        except (TypeError, ValueError, AttributeError):
            return self.refuse("a request that is not a chat")
        self.server.removed |= removed
        link = http.client.HTTPSConnection(self.server.host, timeout=SILENCE)
        try:
            headers = {"Content-Type": "application/json", "Authorization": self.server.key}
            link.request("POST", PATH, json.dumps(body), headers)
            answer = link.getresponse()
            self.send_response(answer.status)
            for name in ("Content-Type", "Retry-After"):
                if value := answer.getheader(name):
                    self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            while data := answer.read1(65536):
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the agent hung up first
        except (OSError, http.client.HTTPException) as error:
            self.server.refused.append(f"the model's service: {type(error).__name__}")
        finally:
            link.close()


class Gate(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """``refused`` lists every other address, ``removed`` every option taken out of a chat."""

    daemon_threads = True

    def __init__(self, path, *, host: str, key: str, model: str):
        self.host, self.key, self.model = host, f"Bearer {key}", model
        self.refused, self.removed = [], set()
        super().__init__(str(path), _Chat)
        threading.Thread(target=self.serve_forever, daemon=True).start()
