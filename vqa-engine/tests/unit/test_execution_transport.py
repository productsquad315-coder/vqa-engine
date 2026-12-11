import http.server
import threading

import pytest

from vqa.execution.transport import Transport, TransportError


def test_transport_raises_transport_error_on_connection_failure():
    with Transport("http://127.0.0.1:1") as t:
        with pytest.raises(TransportError):
            t.send("GET", "/health", timeout_ms=500)


def test_transport_used_outside_context_manager_raises():
    t = Transport("http://127.0.0.1:1")
    with pytest.raises(RuntimeError):
        t.send("GET", "/health")


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    """Records the raw path each request actually arrived with, so a test can
    tell what Transport really put on the wire -- not just what it intended."""

    seen_paths: list[str] = []

    def do_GET(self):
        type(self).seen_paths.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.fixture()
def recording_server():
    _RecordingHandler.seen_paths = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _RecordingHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, _RecordingHandler.seen_paths
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_a_base_url_with_its_own_sub_path_is_kept_not_dropped(recording_server):
    """A base_url like an AWS API Gateway stage ("https://host/prod") has to
    survive being joined with an operation path ("/api/health"), landing the
    request at ".../prod/api/health" -- not ".../api/health" with "prod"
    silently lost. Playwright's APIRequestContext resolves base_url + path by
    the same WHATWG rule a browser uses for `new URL(path, base)`: a path
    starting with "/" REPLACES the base's own path rather than appending to
    it, unless base_url ends in "/" and the path doesn't start with one. This
    reproduces the exact failure found against a real AWS API Gateway target:
    the sub-path silently disappeared and the request landed on the gateway's
    unmapped root, which answered with a generic 403 that read like a
    permissions problem rather than a wrong URL."""
    port, seen_paths = recording_server
    with Transport(f"http://127.0.0.1:{port}/prod") as t:
        resp = t.send("GET", "/api/health")
    assert resp.status == 200
    assert seen_paths == ["/prod/api/health"]


def test_a_root_base_url_is_unaffected(recording_server):
    """The common case (no sub-path at all) must keep working exactly as
    before -- this is what every existing project uses."""
    port, seen_paths = recording_server
    with Transport(f"http://127.0.0.1:{port}") as t:
        resp = t.send("GET", "/api/health")
    assert resp.status == 200
    assert seen_paths == ["/api/health"]


class _NonJsonHandler(http.server.BaseHTTPRequestHandler):
    """A response body is never raw bytes -- found via a real external API
    (Swagger's public Petstore demo) that returns a plain-text error body
    for a bad request. Stored as bytes, that one response crashed
    results.json for the WHOLE run at session teardown (json.dumps can't
    serialize bytes), losing every other test's result along with it."""

    def do_GET(self):
        if self.path == "/plain-text-error":
            self.send_response(400)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"No Order provided. Try again?")
            return
        if self.path == "/invalid-json":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"not actually json")
            return
        if self.path == "/empty-text":
            self.send_response(204)
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture()
def non_json_server():
    server = http.server.HTTPServer(("127.0.0.1", 0), _NonJsonHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_a_non_json_response_body_is_decoded_text_not_bytes(non_json_server):
    with Transport(f"http://127.0.0.1:{non_json_server}") as t:
        resp = t.send("GET", "/plain-text-error")
    assert resp.status == 400
    assert resp.body == "No Order provided. Try again?"
    assert isinstance(resp.body, str)


def test_a_json_content_type_that_fails_to_parse_falls_back_to_decoded_text(non_json_server):
    with Transport(f"http://127.0.0.1:{non_json_server}") as t:
        resp = t.send("GET", "/invalid-json")
    assert resp.body == "not actually json"
    assert isinstance(resp.body, str)


def test_a_204_or_empty_body_is_none(non_json_server):
    with Transport(f"http://127.0.0.1:{non_json_server}") as t:
        resp = t.send("GET", "/empty-text")
    assert resp.body is None
