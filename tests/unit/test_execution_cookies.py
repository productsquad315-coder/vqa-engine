"""`in: cookie` parameters travel as request["cookies"] = {name: value} and
leave the engine as ONE Cookie header."""

import http.server
import json
import threading
from types import SimpleNamespace

import pytest

from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, ResponseSpec
from vqa.execution import fixtures as fixtures_module
from vqa.execution.fixtures import FixtureBuilder, ResourceLedger
from vqa.execution.redact import REDACTED, collect_secret_values, redact_request, scrub_text
from vqa.execution.request_exec import execute, merge_cookies, with_cookies
from vqa.execution.runner import run_test
from vqa.execution.transport import Transport


class _Echo(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def do_GET(self):
        type(self).seen.append(self.headers.get_all("Cookie"))
        raw = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture()
def seen():
    _Echo.seen = []
    return _Echo.seen


OP = Operation("whoami", "GET", "/me", responses={"200": ResponseSpec("200")})


def test_cookies_become_a_single_cookie_header_on_the_wire(server, seen):
    with Transport(server) as t:
        execute(t, OP, {"path": {}, "query": {}, "headers": {}, "body": None, "cookies": {"a": "1", "b": "two"}})
    assert seen == [["a=1; b=two"]]


def test_values_are_percent_encoded_so_they_cannot_split_the_header(server, seen):
    with Transport(server) as t:
        execute(t, OP, {"path": {}, "query": {}, "headers": {}, "body": None,
                        "cookies": {"s": 'x; admin=1, "q" %'}})
    assert seen == [["s=x%3B%20admin=1%2C%20%22q%22%20%25"]]


def test_an_explicit_cookie_header_is_kept_and_wins_on_a_same_name_cookie(server, seen):
    with Transport(server) as t:
        execute(t, OP, {"path": {}, "query": {}, "headers": {"cookie": "sid=explicit; a=hdr"}, "body": None,
                        "cookies": {"sid": "from-param", "b": "2"}})
    assert seen == [["sid=explicit; a=hdr; b=2"]]


def test_extra_headers_cookie_is_merged_too(server, seen):
    with Transport(server) as t:
        execute(t, OP, {"path": {}, "query": {}, "headers": {}, "body": None, "cookies": {"b": "2"}},
                extra_headers={"Cookie": "env=1"})
    assert seen == [["env=1; b=2"]]


def test_no_cookies_leaves_headers_untouched():
    headers = {"X-A": "1"}
    assert merge_cookies(headers, None) is headers
    assert merge_cookies(headers, {}) is headers
    assert merge_cookies({"Cookie": "a=1"}, {"a": "2"}) == {"Cookie": "a=1"}


def test_redact_request_masks_cookie_values_but_keeps_names():
    out = redact_request({"headers": {"Cookie": "a=1"}, "cookies": {"sid": "abc123", "n": 5}}, [])
    assert out["cookies"] == {"sid": REDACTED, "n": REDACTED}
    assert out["headers"]["Cookie"] == REDACTED


def test_cookie_values_in_headers_are_collected_for_text_scrubbing():
    secrets = collect_secret_values([], headers={"Cookie": "sid=abc12345; theme=dark",
                                                 "Set-Cookie": "tok=zzz98765; Path=/; HttpOnly"})
    assert {"abc12345", "zzz98765"} <= secrets
    assert scrub_text("bad session abc12345 / zzz98765", secrets) == f"bad session {REDACTED} / {REDACTED}"


def test_with_cookies_only_adds_the_key_when_there_is_something_to_send():
    assert "cookies" not in with_cookies({"path": {}}, SimpleNamespace())
    assert "cookies" not in with_cookies({"path": {}}, SimpleNamespace(cookies={}))
    assert with_cookies({"path": {}}, SimpleNamespace(cookies={"a": "1"}), {"b": "2"})["cookies"] == {"a": "1", "b": "2"}


def test_single_call_run_sends_and_redacts_cookies_end_to_end(server, seen):
    contract = ContractModel("", (OP,))
    with Transport(server) as t:
        result = run_test(
            {"test_id": "whoami.x", "operation_id": "whoami", "rule": "G2", "expected_status": 200,
             "request": {"path": {}, "query": {}, "headers": {}, "body": None, "cookies": {"sid": "supersecretsid"}},
             "metadata": {}},
            contract, ResourcesConfig(), QAData(), t, "run", [],
        )
    assert seen == [["sid=supersecretsid"]]
    assert result.request["cookies"] == {"sid": REDACTED}
    assert "supersecretsid" not in json.dumps(result.to_json_dict())


def test_fixture_steps_carry_the_baseline_cookies(server, seen, monkeypatch):
    contract = ContractModel("", (OP,))
    resources = ResourcesConfig.model_validate({"fixtures": {"warm": ["whoami"]}})
    monkeypatch.setattr(
        fixtures_module, "build_baseline",
        lambda *a, **k: SimpleNamespace(path={}, query={}, headers={}, body=None, cookies={"fx": "9"}),
    )
    with Transport(server) as t:
        FixtureBuilder(t, contract, resources, QAData(), ResourceLedger()).build("warm")
    assert seen == [["fx=9"]]
