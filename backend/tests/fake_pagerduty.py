"""A stand-in for PagerDuty's Events API v2 on loopback, for tests. Nothing in the tests calls the real one.

    with fake_pagerduty() as pd:          # both regions' URLs point here, through the install's allowlist
        ... send ...
        pd.events                         # each body that arrived, in order, checked against the request rules
        pd.open                           # the alerts open by dedup_key, as PagerDuty would hold them

It answers as the docs say PagerDuty does: 202 with ``{"status": "success", "message": "Event processed",
"dedup_key": ...}`` for an event it takes, 400 for one that breaks the request rules
(tests/pagerduty_schema.py), and whatever ``statuses`` lists in turn when a test wants a 429 or a 5xx. A routing key
not in ``keys`` gets a 400, as a bad key would. A trigger whose dedup_key is open adds to that alert (the
severity it shows is the first one's: the docs don't say a repeat trigger changes it); after a resolve, a
trigger with the key opens a new alert. Docs: https://developer.pagerduty.com/docs/send-alert-event
"""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from agenttel_server.config import settings
from agenttel_server.platform import destinations
from agenttel_server.platform.dispatchers import pagerduty as pagerduty_module
from tests.pagerduty_schema import broken_rules

KEY = "R0utingKeyForTestsOnly0123456789"[:32]  # 32 letters and digits, as PagerDuty's are


@dataclass
class FakePagerDuty:
    """What arrived and what it holds open. ``statuses``: answers to give in turn before 202 (or the rules' 400)."""

    statuses: list[int] = field(default_factory=list)
    keys: frozenset[str] = frozenset({KEY})
    events: list[dict] = field(default_factory=list)  # every body that arrived, taken or not
    taken: list[dict] = field(default_factory=list)  # the bodies it answered 202
    open: dict[str, dict] = field(default_factory=dict)  # dedup_key -> the trigger that opened the alert, and its log
    alerts_opened: int = 0
    paths: list[str] = field(default_factory=list)
    url: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def answer(self, path: str, raw: bytes) -> tuple[int, dict]:
        with self._lock:
            self.paths.append(path)
            try:
                body = json.loads(raw)
            except ValueError:
                return 400, {"status": "invalid event", "message": "Event object is invalid", "errors": ["bad JSON"]}
            self.events.append(body)
            if self.statuses:
                status = self.statuses.pop(0)
                if status != 202:
                    return status, {"status": "error", "message": "test answer"}
            broken = broken_rules(body)
            if broken:
                return 400, {"status": "invalid event", "message": "Event object is invalid", "errors": broken}
            if body["routing_key"] not in self.keys:
                return 400, {"status": "invalid event", "message": "Event object is invalid", "errors": ["Invalid routing key"]}
            self.taken.append(body)
            key = body.get("dedup_key") or f"made-{len(self.taken)}"
            if body["event_action"] == "trigger":
                if key in self.open:
                    self.open[key]["log"].append(body["payload"]["severity"])
                else:
                    self.open[key] = {"first": body, "log": [body["payload"]["severity"]]}
                    self.alerts_opened += 1
            elif body["event_action"] == "resolve":
                self.open.pop(key, None)  # a resolve with nothing open is dropped
            return 202, {"status": "success", "message": "Event processed", "dedup_key": key}

    def of(self, action: str) -> list[dict]:
        """The bodies taken with this event_action."""
        return [body for body in self.taken if body["event_action"] == action]


@contextlib.contextmanager
def fake_pagerduty(*statuses: int, keys: frozenset[str] = frozenset({KEY}), frontend_url: str = "") -> Iterator[FakePagerDuty]:
    """A FakePagerDuty on loopback, both regions' URLs pointing at it (``/us``, ``/eu``), let through the install's
    allowlist as a destination it sends to."""
    fake = FakePagerDuty(statuses=list(statuses), keys=keys)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server's naming
            status, answer = fake.answer(self.path, self.rfile.read(int(self.headers.get("Content-Length", 0))))
            data = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    urls = {region: f"{fake.url}/{region}/v2/enqueue" for region in ("us", "eu")}
    try:
        with (
            patch.dict(pagerduty_module.EVENTS_URLS, urls),
            patch.object(settings, "notify_allowed_private_destinations", "127.0.0.1"),
            patch.object(destinations, "is_install_tenant", lambda: True),
            patch.object(settings, "frontend_url", frontend_url),
        ):
            destinations._parse_allowlist.cache_clear()
            yield fake
    finally:
        destinations._parse_allowlist.cache_clear()
        server.shutdown()
        server.server_close()
