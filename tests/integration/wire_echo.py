"""A real local HTTP server that records exactly what arrived on the wire:
request target (path + query, undecoded), headers in arrival order, body bytes.
Used to prove transmitted bytes, not what the engine intended to send."""

from __future__ import annotations

import http.server
import json
import threading
from dataclasses import dataclass, field


@dataclass
class Received:
    method: str
    target: str  # raw request-target, e.g. /items/1,2?ids=1&ids=2
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str | None:
        for key, value in self.headers:
            if key.lower() == name.lower():
                return value
        return None

    @property
    def path(self) -> str:
        return self.target.split("?", 1)[0]

    @property
    def query(self) -> str:
        return self.target.split("?", 1)[1] if "?" in self.target else ""


@dataclass
class EchoServer:
    received: list[Received] = field(default_factory=list)
    server: http.server.HTTPServer | None = None
    thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def last(self) -> Received:
        return self.received[-1]

    def start(self) -> "EchoServer":
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length) if length else b""
                outer.received.append(Received(self.command, self.path, list(self.headers.items()), body))
                payload = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)


def parse_multipart(content_type: str, body: bytes) -> list[dict]:
    """Minimal RFC 7578 parser: [{name, filename, content_type, data}], in order."""
    assert content_type.startswith("multipart/form-data; boundary="), content_type
    boundary = content_type.split("boundary=", 1)[1].encode()
    assert body.endswith(b"--" + boundary + b"--\r\n"), body[-80:]
    parts = []
    for chunk in body.split(b"--" + boundary)[1:-1]:
        head, _, data = chunk.partition(b"\r\n\r\n")
        assert data.endswith(b"\r\n")
        info: dict = {"name": None, "filename": None, "content_type": None, "data": data[:-2]}
        for line in head.strip(b"\r\n").split(b"\r\n"):
            key, _, value = line.decode().partition(": ")
            if key.lower() == "content-disposition":
                for piece in value.split("; ")[1:]:
                    k, _, v = piece.partition("=")
                    info[k] = v.strip('"')
            elif key.lower() == "content-type":
                info["content_type"] = value
        parts.append(info)
    return parts
