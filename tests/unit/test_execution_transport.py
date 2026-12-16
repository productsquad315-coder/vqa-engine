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


class _FormHandler(http.server.BaseHTTPRequestHandler):
    received: list[tuple[str, bytes]] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        type(self).received.append((self.headers.get("Content-Type", ""), body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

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


def test_urlencoded_form_body_is_sent_on_the_wire():
    _FormHandler.received = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _FormHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with Transport(f"http://127.0.0.1:{server.server_address[1]}") as transport:
            response = transport.send("POST", "/submit", form_body={"name": "Ada Lovelace", "active": True})
    finally:
        server.shutdown()
        thread.join(timeout=5)

    assert response.status == 200
    [(content_type, body)] = _FormHandler.received
    assert content_type.startswith("application/x-www-form-urlencoded")
    assert body in {b"name=Ada+Lovelace&active=true", b"active=true&name=Ada+Lovelace"}


# -- array query parameters reach the wire as the spec declares them ----------

from urllib.parse import parse_qsl, urlsplit

from vqa.contract import load_contract
from vqa.execution.request_exec import execute
from vqa.execution.transport import encode_query


@pytest.mark.parametrize("style, explode, expected_pairs", [
    (None, None, [("ids", "1"), ("ids", "2")]),                # OpenAPI 3 default: form + explode
    ("form", True, [("ids", "1"), ("ids", "2")]),               # Swagger 2 collectionFormat: multi
    ("form", False, [("ids", "1,2")]),                          # Swagger 2 collectionFormat: csv
    ("pipeDelimited", False, [("ids", "1|2")]),                 # Swagger 2 collectionFormat: pipes
    ("spaceDelimited", False, [("ids", "1 2")]),                # Swagger 2 collectionFormat: ssv
])
def test_encode_query_serializes_arrays_per_declared_style(style, explode, expected_pairs):
    encoded = encode_query({"ids": [1, 2]}, {"ids": (style, explode)})
    assert parse_qsl(encoded, keep_blank_values=True) == expected_pairs


def test_encode_query_leaves_scalars_alone_and_stringifies_booleans():
    encoded = encode_query({"q": "a b&c", "flag": True, "tags": ["x"]})
    assert parse_qsl(encoded) == [("q", "a b&c"), ("flag", "true"), ("tags", "x")]


def test_encode_query_supports_the_preserved_swagger_tsv_format():
    encoded = encode_query({"ids": [1, 2]}, {"ids": ("form", False, "tsv")})
    assert parse_qsl(encoded, keep_blank_values=True) == [("ids", "1\t2")]


def test_encode_query_rejects_an_unsupported_array_style_instead_of_sending_csv():
    with pytest.raises(ValueError, match="unsupported query array style"):
        encode_query({"ids": [1, 2]}, {"ids": ("deepObject", True)})


@pytest.mark.parametrize("collection_format, expected_pairs", [
    ("multi", [("ids", "1"), ("ids", "2")]),
    ("csv", [("ids", "1,2")]),
    ("pipes", [("ids", "1|2")]),
    ("ssv", [("ids", "1 2")]),
    ("tsv", [("ids", "1\t2")]),
])
def test_a_swagger2_array_is_sent_in_its_declared_collection_format(
    recording_server, tmp_path, collection_format, expected_pairs,
):
    import json

    from vqa.contract.swagger2 import convert_swagger2_to_openapi3

    port, seen_paths = recording_server
    spec = convert_swagger2_to_openapi3({
        "swagger": "2.0", "info": {"title": "arrays", "version": "1"},
        "paths": {"/search": {"get": {
            "operationId": "search",
            "parameters": [{
                "name": "ids", "in": "query", "type": "array", "collectionFormat": collection_format,
                "items": {"type": "integer"},
            }],
            "responses": {"200": {"description": "ok"}},
        }}},
    })
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    operation = load_contract(spec_path).get("search")

    with Transport(f"http://127.0.0.1:{port}") as t:
        execute(t, operation, {"query": {"ids": [1, 2]}})

    assert parse_qsl(urlsplit(seen_paths[0]).query, keep_blank_values=True) == expected_pairs


@pytest.mark.parametrize("style, explode, expected_pairs", [
    ("form", True, [("ids", "1"), ("ids", "2")]),
    ("form", False, [("ids", "1,2")]),
    ("spaceDelimited", False, [("ids", "1 2")]),
    ("pipeDelimited", False, [("ids", "1|2")]),
])
def test_an_openapi_array_is_sent_on_the_wire_using_style_and_explode(
    recording_server, tmp_path, style, explode, expected_pairs,
):
    import json

    port, seen_paths = recording_server
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "arrays", "version": "1"},
        "paths": {"/search": {"get": {
            "operationId": "search",
            "parameters": [{
                "name": "ids", "in": "query", "style": style, "explode": explode,
                "schema": {"type": "array", "items": {"type": "integer"}},
            }],
            "responses": {"200": {"description": "ok"}},
        }}},
    }
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    operation = load_contract(spec_path).get("search")

    with Transport(f"http://127.0.0.1:{port}") as transport:
        execute(transport, operation, {"query": {"ids": [1, 2]}})

    assert parse_qsl(urlsplit(seen_paths[0]).query, keep_blank_values=True) == expected_pairs


# -- a wrong-typed body on a form / multipart operation is sent, not a crash ---


class _PostRecorder(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, bytes]] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        type(self).seen.append((self.path, body))
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("media_type, file_field", [
    ("application/x-www-form-urlencoded", False),
    ("multipart/form-data", True),
])
def test_a_bare_string_body_on_a_form_operation_is_sent_instead_of_crashing(tmp_path, media_type, file_field):
    import json

    from vqa.contract.swagger2 import convert_swagger2_to_openapi3

    parameters = [{"name": "note", "in": "formData", "type": "string"}]
    if file_field:
        parameters.append({"name": "attachment", "in": "formData", "type": "file"})
    spec = convert_swagger2_to_openapi3({
        "swagger": "2.0", "info": {"title": "forms", "version": "1"}, "consumes": [media_type],
        "paths": {"/submit": {"post": {
            "operationId": "submit", "parameters": parameters, "responses": {"400": {"description": "bad"}},
        }}},
    })
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    operation = load_contract(spec_path).get("submit")

    _PostRecorder.seen = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _PostRecorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with Transport(f"http://127.0.0.1:{server.server_address[1]}") as t:
            response = execute(t, operation, {"body": "not_an_object"})
    finally:
        server.shutdown()
        thread.join(timeout=5)

    assert response.status == 400
    assert _PostRecorder.seen and b"not_an_object" in _PostRecorder.seen[0][1]


class _BodyEdgeHandler(http.server.BaseHTTPRequestHandler):
    def _reply(self, body: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self._reply({"/empty": b"", "/bom": b'\xef\xbb\xbf{"a": 1}'}.get(self.path, b"<html>oops</html>"))

    do_HEAD = do_GET

    def log_message(self, *args):
        pass


@pytest.fixture()
def body_edge_server():
    server = http.server.HTTPServer(("127.0.0.1", 0), _BodyEdgeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_an_empty_json_response_body_is_none_not_an_empty_string(body_edge_server):
    with Transport(f"http://127.0.0.1:{body_edge_server}") as t:
        assert t.send("GET", "/empty").body is None
        assert t.send("HEAD", "/empty").body is None


def test_a_bom_prefixed_json_body_is_still_parsed(body_edge_server):
    with Transport(f"http://127.0.0.1:{body_edge_server}") as t:
        resp = t.send("GET", "/bom")
    assert resp.body == {"a": 1}
    assert resp.json_error is None


def test_a_json_content_type_with_an_unparseable_body_is_flagged(body_edge_server):
    with Transport(f"http://127.0.0.1:{body_edge_server}") as t:
        resp = t.send("GET", "/html")
    assert resp.body == "<html>oops</html>"
    assert resp.json_error


def test_a_transport_error_never_echoes_request_headers_or_query_secrets():
    """Playwright appends a call log with every request header (Authorization
    included) and the full query string to its error message."""
    with Transport("http://127.0.0.1:1") as t:
        with pytest.raises(TransportError) as excinfo:
            t.send("GET", "/x", headers={"Authorization": "Bearer SUPERSECRET"}, query={"api_key": "QSECRET"},
                   timeout_ms=500)
    assert "SUPERSECRET" not in str(excinfo.value)
    assert "QSECRET" not in str(excinfo.value)


class _Behaviours(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    hits: list[str] = []

    def do_GET(self):
        import gzip
        import time

        type(self).hits.append(self.path)
        if self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", "/final")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/final":
            self._reply(b'{"final": true}', "application/json")
        elif self.path == "/gzip":
            self._reply(gzip.compress(b'{"z": 1}'), "application/json", [("Content-Encoding", "gzip")])
        elif self.path == "/latin1":
            self._reply('{"n": "caf\xe9"}'.encode("latin-1"), "application/json")
        elif self.path == "/dup":
            self._reply(b"ok", "text/plain", [("X-Multi", "a"), ("X-Multi", "b"), ("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")])
        elif self.path == "/hang":
            time.sleep(3)
        elif self.path == "/stall-body":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b'{"a":')
            self.wfile.flush()
            time.sleep(3)

    def _reply(self, body, content_type, extra=()):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        for key, value in extra:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture()
def behaviours():
    _Behaviours.hits = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Behaviours)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


def test_a_redirect_is_reported_as_the_redirect_not_the_page_it_points_at(behaviours):
    with Transport(behaviours) as t:
        resp = t.send("GET", "/redir")
    assert resp.status == 302
    assert {k.lower(): v for k, v in resp.headers.items()}["location"] == "/final"
    assert _Behaviours.hits == ["/redir"]


def test_following_redirects_is_opt_in(behaviours):
    with Transport(behaviours, follow_redirects=True) as t:
        resp = t.send("GET", "/redir")
    assert resp.status == 200 and resp.body == {"final": True}


def test_gzip_is_decoded_non_utf8_is_reported_and_duplicate_headers_are_joined(behaviours):
    with Transport(behaviours) as t:
        assert t.send("GET", "/gzip").body == {"z": 1}
        latin = t.send("GET", "/latin1")
        dup = t.send("GET", "/dup")
    assert latin.json_error and "caf" in latin.body
    assert dup.headers["x-multi"] == "a, b"
    assert dup.headers["set-cookie"].split("\n") == ["a=1", "b=2"]


def test_a_stalled_response_body_is_a_transport_error_not_a_hang(behaviours):
    import time

    started = time.monotonic()
    with Transport(behaviours) as t:
        with pytest.raises(TransportError):
            t.send("GET", "/stall-body", timeout_ms=500)
    assert time.monotonic() - started < 2.5


def test_the_request_timeout_can_be_set_from_the_environment(behaviours, monkeypatch):
    monkeypatch.setenv("GOVI_REQUEST_TIMEOUT_MS", "400")
    with Transport(behaviours) as t:
        with pytest.raises(TransportError, match="Timeout 400ms"):
            t.send("GET", "/hang")


def test_repeated_timeouts_trip_a_breaker_so_a_hung_host_cannot_stall_the_run(behaviours, monkeypatch):
    from vqa.execution import transport as transport_module

    monkeypatch.setattr(transport_module, "_BREAKER_THRESHOLD", 2)
    with Transport(behaviours) as t:
        for _ in range(2):
            with pytest.raises(TransportError, match="Timeout"):
                t.send("GET", "/hang", timeout_ms=200)
        hits_before = len(_Behaviours.hits)
        with pytest.raises(TransportError, match="unresponsive"):
            t.send("GET", "/final")
        assert len(_Behaviours.hits) == hits_before  # fast-failed without touching the wire
        monkeypatch.setattr(transport_module, "_BREAKER_COOLDOWN_S", 0.0)
        t._tripped_until = 0.0
        assert t.send("GET", "/final").status == 200  # a probe after the cool-down recovers
        assert t._consecutive_timeouts == 0
