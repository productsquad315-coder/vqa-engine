"""A small widget API with four PLANTED flaws, for `qa demo`.

It exists so a newcomer can see Govi Testing Engine find real problems in about twenty seconds
with no configuration, no account and no network. Everything is standard
library (the test-only FastAPI apps are not installed for users), binds to
127.0.0.1 only, and is deterministic: ids are w1, w2, ... per server.

The planted flaws (what the demo should find):

1. POST /widgets accepts a body with no ``label`` although the contract
   requires it (and declares 422).
2. GET /widgets/{id} returns ``quantity`` as a string although the contract
   says integer.
3. DELETE /widgets/{id} never checks the API key although the contract
   requires one (and declares 401).
4. POST /widgets with a malformed JSON body crashes with HTTP 500 instead of
   a client error.
"""

from __future__ import annotations

import itertools
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

API_KEY = "demo-key"

PLANTED_FLAWS = (
    "POST /widgets accepts a widget with no label (the contract requires one)",
    "GET /widgets/{id} returns quantity as text instead of a number",
    "DELETE /widgets/{id} works without an API key",
    "POST /widgets crashes with HTTP 500 on malformed JSON",
)

_WIDGET = {
    "type": "object",
    "required": ["widget_id", "label", "quantity"],
    "properties": {
        "widget_id": {"type": "string"},
        "label": {"type": "string"},
        "quantity": {"type": "integer"},
    },
}
_ERROR = {"type": "object", "properties": {"error": {"type": "string"}}}


def _responses(success: str, *, with_422: bool = False, with_404: bool = False) -> dict[str, Any]:
    responses: dict[str, Any] = {success: {"description": "OK"}, "401": {"description": "Missing or invalid API key"}}
    if with_404:
        responses["404"] = {"description": "No such widget"}
    if with_422:
        responses["422"] = {"description": "The request body is invalid"}
    return responses


OPENAPI: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "Govi Testing Engine demo widgets", "version": "1.0.0"},
    "security": [{"ApiKey": []}],
    "components": {
        "securitySchemes": {"ApiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}},
        "schemas": {"Widget": _WIDGET, "Error": _ERROR},
    },
    "paths": {
        "/health": {"get": {
            "operationId": "health", "security": [],
            "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": {
                "type": "object", "properties": {"status": {"type": "string"}}}}}}},
        }},
        "/widgets": {"post": {
            "operationId": "createWidget",
            "requestBody": {"required": True, "content": {"application/json": {"schema": {
                "type": "object", "required": ["label", "quantity"],
                "properties": {
                    "label": {"type": "string", "minLength": 1},
                    "quantity": {"type": "integer", "minimum": 1},
                },
            }}}},
            "responses": {**_responses("201", with_422=True), "201": {
                "description": "Created",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Widget"}}},
            }},
        }},
        "/widgets/{widget_id}": {
            "parameters": [{"name": "widget_id", "in": "path", "required": True, "schema": {"type": "string"}}],
            "get": {"operationId": "getWidget", "responses": {**_responses("200", with_404=True), "200": {
                "description": "The widget",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Widget"}}},
            }}},
            "delete": {"operationId": "deleteWidget", "responses": _responses("204", with_404=True)},
        },
    },
}

RESOURCES = {
    "resources": {"widget": {
        "created_by": ["createWidget"],
        "id": "$.widget_id",
        "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
        "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
        "lifecycle": {},
    }},
    "fixtures": {"widget": ["createWidget"]},
    "bind": {"path.widget_id": "widget"},
}


def _handler_class(store: dict[str, dict[str, Any]], counter: "itertools.count[int]", lock: threading.Lock):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # keep the demo's terminal output clean
            pass

        def _send(self, status: int, body: Any = None) -> None:
            payload = b"" if body is None else json.dumps(body).encode("utf-8")
            self.send_response(status)
            if payload:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _authorized(self) -> bool:
            return self.headers.get("X-API-Key") == API_KEY

        def _widget_id(self) -> str | None:
            parts = self.path.split("?")[0].strip("/").split("/")
            return parts[1] if len(parts) == 2 and parts[0] == "widgets" else None

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            path = self.path.split("?")[0]
            if path == "/health":
                return self._send(200, {"status": "ok"})
            widget_id = self._widget_id()
            if widget_id is None:
                return self._send(404, {"error": "not_found"})
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            with lock:
                widget = store.get(widget_id)
            if widget is None:
                return self._send(404, {"error": "not_found"})
            # PLANTED FLAW 2: quantity leaves as text.
            return self._send(200, {**widget, "quantity": str(widget["quantity"])})

        def do_POST(self) -> None:  # noqa: N802
            if self.path.split("?")[0] != "/widgets":
                self._read_body()
                return self._send(404, {"error": "not_found"})
            raw = self._read_body()
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                # PLANTED FLAW 4: a client mistake becomes a server crash.
                return self._send(500, {"error": "internal_server_error"})
            if not isinstance(body, dict):
                return self._send(422, {"error": "body must be an object"})
            quantity = body.get("quantity")
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
                return self._send(422, {"error": "quantity must be a positive integer"})
            label = body.get("label", "")  # PLANTED FLAW 1: a missing label is accepted.
            if not isinstance(label, str):
                return self._send(422, {"error": "label must be text"})
            with lock:
                widget_id = f"w{next(counter)}"
                store[widget_id] = {"widget_id": widget_id, "label": label, "quantity": quantity}
                created = dict(store[widget_id])
            return self._send(201, created)

        def do_DELETE(self) -> None:  # noqa: N802
            widget_id = self._widget_id()
            if widget_id is None:
                return self._send(404, {"error": "not_found"})
            # PLANTED FLAW 3: no API-key check on DELETE.
            with lock:
                existed = store.pop(widget_id, None) is not None
            return self._send(204) if existed else self._send(404, {"error": "not_found"})

        def _method_not_allowed(self) -> None:
            self._read_body()
            self._send(405, {"error": "method_not_allowed"})

        do_PUT = do_PATCH = _method_not_allowed  # noqa: N815

    return Handler


class DemoServer:
    """Run the demo API on a free localhost port for the duration of a `with`."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self._store: dict[str, dict[str, Any]] = {}
        self._httpd = ThreadingHTTPServer(
            (host, port), _handler_class(self._store, itertools.count(1), threading.Lock())
        )
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True, name="vqa-demo-api")

    @property
    def url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def widgets(self) -> dict[str, dict[str, Any]]:
        return self._store

    def start(self) -> "DemoServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "DemoServer":
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()


__all__ = ["API_KEY", "DemoServer", "OPENAPI", "PLANTED_FLAWS", "RESOURCES"]
