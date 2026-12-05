"""Webhooks for tests: a fake transport, and a local HTTP server that records posts."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeWebhook:
    """A transport that records requests and answers from a script (then 200)."""

    def __init__(self, *responses: int | OSError) -> None:
        self.responses = list(responses)
        self.requests: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        assert body is not None
        self.requests.append((method, url, dict(headers), json.loads(body)))
        response = self.responses.pop(0) if self.responses else 200
        if isinstance(response, OSError):
            raise response
        return response, b"invalid_token" if response >= 300 else b"ok"

    @property
    def texts(self) -> list[str]:
        return [payload["text"] for *_, payload in self.requests]


@dataclass
class Received:
    """What the server was sent, and the statuses it answers with (then 200)."""

    url: str = ""
    statuses: list[int] = field(default_factory=list)
    posts: list[dict[str, Any]] = field(default_factory=list)
    headers: list[dict[str, str]] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


@contextmanager
def serve_webhook(*statuses: int) -> Iterator[Received]:
    """Serve on 127.0.0.1 until the ``with`` block ends."""
    received = Received(statuses=list(statuses))

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            received.posts.append(json.loads(body))
            received.headers.append(dict(self.headers))
            received.paths.append(self.path)
            status = received.statuses.pop(0) if received.statuses else 200
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b"ok" if status < 300 else b"no")

        def log_message(self, format: str, *args: Any) -> None:
            pass  # keep test output quiet

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    received.url = f"http://127.0.0.1:{server.server_address[1]}/hooks/secret-token"
    try:
        yield received
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
