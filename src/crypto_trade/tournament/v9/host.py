"""One bounded participant dispatcher, with identity fixed by its host endpoint."""

from __future__ import annotations

import json
import socketserver
import tempfile
from pathlib import Path

from .artifacts import canonical
from .budgets import BudgetExceeded
from .host_server import BoundedUnixServer
from .platform import participant_feedback
from .source_review import review

MAX_MESSAGE = 1_048_576


class TeamDispatcher:
    def __init__(self, service, team):
        self.service, self.team = service, team

    def admit(self, size):
        self.service.ledger.admit_request(self.team, size)

    def dispatch(self, data, *, size=None, invalid=False, before_decode=None, admission=None):
        """Admit every attempt, including malformed files, before examining its operation.

        A mailbox can durably snapshot admitted bytes before decoding. Returning false from
        its callback means a previously accepted identity must await reconciliation, never
        execute twice. Responses contain only the existing participant error vocabulary.
        """
        try:
            (admission or self.admit)(min(MAX_MESSAGE, len(data) if size is None else size))
            if before_decode is not None and not before_decode():
                return None
            if invalid or len(data) > MAX_MESSAGE or not data.endswith(b"\n"):
                raise ValueError("protocol envelope")
            message = json.loads(data)
            if not isinstance(message, dict):
                raise ValueError("protocol object")
            response = {"ok": True, "result": self.operation(message)}
            # Leave space for a mailbox's request identity envelope.
            if len(canonical(response)) > MAX_MESSAGE - 1024:
                raise ValueError("feedback envelope")
            return response
        except BudgetExceeded:
            return {"ok": False, "error": "budget_or_freeze_refusal"}
        except (ValueError, TypeError, KeyError, UnicodeError):
            return {"ok": False, "error": "invalid_request"}
        except Exception:
            return {"ok": False, "error": "organizer_incident"}

    def operation(self, message):
        operation = message.get("operation")
        if operation == "handoff" and set(message) == {"operation", "role", "message"}:
            self.service.ledger.handoff(self.team, message["role"], message["message"])
            return {"queued": True}
        if operation == "budget" and set(message) == {"operation"}:
            return self.service.ledger.status(self.team)
        if operation == "preregister" and set(message) == {"operation", "specification"}:
            return self.service.preregister(self.team, message["specification"])
        if operation == "validate" and set(message) in (
            {"operation", "source"},
            {"operation", "source", "configuration"},
        ):
            options = {}
            sdk = getattr(getattr(self.service, "worker", None), "sdk_package", "t9sdk")
            if sdk in ("t10sdk", "t11sdk", "t12sdk", "t13sdk"):
                options["sdk_package"] = sdk
            findings = review(message["source"], asset_names=frozenset(), **options)
            if findings:
                return {
                    "source_valid": False,
                    "findings": sorted({f.kind for f in findings}),
                    "performance_ticket_spent": False,
                }
            held = self.service.ledger.status(self.team)
            if (
                not held["running"]
                or held["frozen"]
                or held["active_seconds"] >= held.get("active_seconds_limit", 3600)
            ):
                raise BudgetExceeded("structural validation outside active research")
            if self.service.validation_data is None:
                raise ValueError("organizer did not prepare interface-check data")
            from .platform import validate_configuration
            from .validation import check

            configuration = message.get("configuration", {})
            validate_configuration(configuration)
            with tempfile.TemporaryDirectory(
                prefix=getattr(self.service, "edition", "top40v9") + "-validate-",
                dir=self.service.root,
            ) as temporary:
                source = Path(temporary) / "strategy.py"
                source.write_text(message["source"])
                result = check(
                    source,
                    configuration,
                    store=self.service.validation_data,
                    worker=self.service.worker_for(self.team, configuration),
                )
            return {"source_valid": True, **result}
        if operation == "evaluate" and set(message) == {
            "operation",
            "source",
            "configuration",
            "kind",
        }:
            if message["kind"] not in ("baseline", "main"):
                raise ValueError("reserved diagnostic kind")
            if not isinstance(message["source"], str) or len(message["source"].encode()) > 262144:
                raise ValueError("source envelope")
            with tempfile.TemporaryDirectory(
                prefix=getattr(self.service, "edition", "top40v9") + "-source-",
                dir=self.service.root,
            ) as temporary:
                path = Path(temporary) / "strategy.py"
                path.write_text(message["source"])
                result = self.service.evaluate(
                    self.team, path, message["configuration"], kind=message["kind"]
                )
            return participant_feedback(result)
        if operation == "freeze" and set(message) == {"operation", "identity"}:
            return self.service.freeze(self.team, message["identity"])
        raise ValueError("unknown or malformed participant operation")


class TeamServer(TeamDispatcher, BoundedUnixServer):
    daemon_threads = True
    block_on_close = True

    def __init__(self, address, service, team):
        TeamDispatcher.__init__(self, service, team)
        BoundedUnixServer.__init__(self, str(address), Handler, workers=2)
        Path(address).chmod(0o600)

    def start(self):
        import threading

        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    def stop(self):
        self.close_connections()
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5)
        Path(self.server_address).unlink(missing_ok=True)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        try:
            data = self.rfile.readline(MAX_MESSAGE + 1)
            response = self.server.dispatch(data)
        except Exception:
            # Host logs can retain diagnostics separately; exception payloads are never feedback.
            response = {"ok": False, "error": "organizer_incident"}
        self.wfile.write(canonical(response) + b"\n")
