"""Every runner (not just the single-call one) must keep secret values out of
the TestResult it returns: failure reasons, step/poll/page bodies, evidence,
response. The fake server below leaks a credential three ways -- under a
sensitive field name (which is how the engine learns the value), echoed inside
an unnamed `detail` field, and in a non-sensitive response header -- and
echoes the caller's own Authorization header. Each runner's result is then
serialised and must not contain any of them."""

import http.server
import json
import threading

import pytest

from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract.loader import build_contract_model, load_spec
from vqa.execution import runner as runner_module
from vqa.execution.runner import run_test
from vqa.execution.transport import Transport

API_KEY = "SECRET-api-key-9f8e7d"
SESSION = "COOKIE-sid-77aa11bb"
CALLER = "REQSECRET-bearer-1234abcd"
SECRETS = (API_KEY, SESSION, CALLER)


class _Leaky(http.server.BaseHTTPRequestHandler):
    def _send(self, status, payload=None):
        auth = self.headers.get("Authorization", "")
        if payload is not None:
            payload = {**payload, "api_key": API_KEY, "detail": f"issued {API_KEY} sid {SESSION} you={auth}"}
        raw = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", f"sid={SESSION}; Path=/; HttpOnly")
        self.send_header("X-Echo", API_KEY)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_POST(self):
        self._body()
        path = self.path.split("?")[0]
        if path == "/widgets":
            self._send(201, {"widget_id": "w1", "status": "draft"})
        elif path == "/exports":
            self._send(202, {"job_id": "j1"})
        elif path == "/graphql":
            self._send(200, {"errors": [{"message": f"bad token {API_KEY}"}]})
        else:
            self._send(201, {"id": "i1"})

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/widgets/"):
            if path.endswith("nonexistent-00000000"):
                return self._send(404, {"error": "not found"})
            return self._send(200, {"widget_id": "w1", "status": "draft"})
        if path == "/exports/j1":
            return self._send(200, {"status": "queued"})
        if path == "/items":
            return self._send(200, {"items": [{"id": "a", "status": "x", "rank": 1, "note": API_KEY}]})
        self._send(200, {"ok": True})

    def do_PATCH(self):
        self._body()
        self._send(200, {"widget_id": "w1", "status": "active"})

    def do_DELETE(self):
        self._send(204)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def transport():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Leaky)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with Transport(f"http://127.0.0.1:{server.server_address[1]}") as t:
        yield t
    server.shutdown()
    thread.join(timeout=5)


_JSON = {"content": {"application/json": {"schema": {"type": "object"}}}}


def _spec():
    responses = {"200": {"description": "ok", **_JSON}, "201": {"description": "created", **_JSON},
                 "202": {"description": "accepted", **_JSON}, "204": {"description": "none"},
                 "404": {"description": "missing", **_JSON}}
    widget_id = [{"name": "widget_id", "in": "path", "required": True, "schema": {"type": "string"}}]

    def op(operation_id, parameters=()):
        return {"operationId": operation_id, "parameters": list(parameters), "responses": responses}

    return {
        "openapi": "3.0.3", "info": {"title": "leaky", "version": "1"},
        "paths": {
            "/widgets": {"post": op("createWidget")},
            "/widgets/{widget_id}": {
                "get": op("getWidget", widget_id), "patch": op("patchWidget", widget_id),
                "delete": op("deleteWidget", widget_id)},
            "/idem": {"post": op("repeat")},
            "/items": {"get": op("listItems")},
            "/exports": {"post": op("startExport")},
            "/exports/{job_id}": {"get": op("getExport", [
                {"name": "job_id", "in": "path", "required": True, "schema": {"type": "string"}}])},
            "/search": {"get": op("search")},
        },
    }


@pytest.fixture(scope="module")
def contract(tmp_path_factory):
    path = tmp_path_factory.mktemp("spec") / "openapi.json"
    path.write_text(json.dumps(_spec()), encoding="utf-8")
    return build_contract_model(load_spec(path), str(path))


def _resources(**extra):
    return ResourcesConfig.model_validate({
        "resources": {"widget": {
            "created_by": ["createWidget"], "id": "$.widget_id", "tenant_scoped": True,
            "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
            "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
            "lifecycle": {"not_found_status": 404, "update": {
                "operation": "patchWidget", "path": {"widget_id": "{id}"}, "body": {"action": "x"},
                "expect": {"status": 200, "body": {"status": "never"}}}, "final_expect": {"status": 200}},
        }},
        "fixtures": {"widget": ["createWidget"], "active_widget": [
            "createWidget", {"operation": "patchWidget", "path": {"widget_id": "<fixture:widget>"}}]},
        "transactional_integrity": {"active_widget": {"after_step": 0, "override": {"body": {"action": "bad"}}}},
        "transitions": [{
            "resource": "widget",
            "allowed": {"operation": "patchWidget", "path": {"widget_id": "{id}"}, "body": {"action": "a"}},
            "forbidden": {"operation": "patchWidget", "path": {"widget_id": "{id}"}, "body": {"action": "a"}},
            "forbidden_status": 409, "final_expect": {"status": 200},
        }],
        **extra,
    })


def _def(rule, operation_id, kind, **metadata):
    return {"test_id": f"{operation_id}.{kind}", "operation_id": operation_id, "rule": rule, "request": {},
            "metadata": {"kind": kind, **metadata}}


_CASES = {
    "G7": _def("G7", "getWidget", "cross_tenant", resource_name="widget"),
    "G8": {**_def("G8", "repeat", "idempotency"), "expected_status": 409,
           "request": {"path": {}, "query": {}, "headers": {}, "body": None}},
    "G9": _def("G9", "patchWidget", "partial_failure", fixture_name="active_widget"),
    "G14": _def("G14", "createWidget", "lifecycle", resource_name="widget"),
    "G15": _def("G15", "listItems", "pagination", pagination={
        "operation": "listItems", "page_parameter": "page", "items_path": "$.items", "item_id_path": "$.id"}),
    "G16": _def("G16", "startExport", "async_job", async_job={
        "start_operation": "startExport", "job_id_path": "$.job_id",
        "poll": {"operation": "getExport", "path": {"job_id": "{id}"}}, "status_path": "$.status",
        "success_statuses": ["completed"], "failure_statuses": ["failed"], "max_attempts": 2, "poll_interval_ms": 0}),
    "G17": _def("G17", "search", "rate_limit", rate_limit={"operation": "search", "retry_attempts": 1, "retry_statuses": [200]}),
    "G18": _def("G18", "listItems", "collection_invariants", collection={
        "operation": "listItems", "items_path": "$.items", "item_id_path": "$.id",
        "filter_field_path": "$.status", "filter_value": "other"}),
    "G19": _def("G19", "patchWidget", "transition", index=0),
    "G20": _def("G20", "search", "method_enforcement", method_enforcement={
        "operation": "search", "method": "POST", "expected_status": 405}),
    "GQL": _def("GQL", "search", "graphql", graphql={"name": "g", "path": "/graphql", "query": "{ x }", "expected_status": 200}),
}


def _run(rule, transport, contract):
    return run_test(
        _CASES[rule], contract, _resources(), QAData(), transport, "run", [],
        extra_headers={"Authorization": f"Bearer {CALLER}"},
        secondary_tenant_headers={"Authorization": "Bearer other-tenant"},
    )


@pytest.mark.parametrize("rule", sorted(_CASES))
def test_no_runner_lets_a_secret_into_its_result(rule, transport, contract):
    result = _run(rule, transport, contract)
    dumped = json.dumps(result.to_json_dict())
    assert result.status != "Pass", "the fake API is wrong everywhere; every case is expected to fail"
    for secret in SECRETS:
        assert secret not in dumped, f"{rule}: {secret} leaked into {result.status} result"


@pytest.mark.parametrize("rule", sorted(_CASES))
def test_every_non_passing_result_states_a_cause_and_the_evidence_keys(rule, transport, contract):
    result = _run(rule, transport, contract)
    assert result.cause, f"{rule} left cause unset on a {result.status} result"
    assert "request_sent" in result.evidence
    assert "response_received" in result.evidence


def test_the_scrub_is_what_removes_them(transport, contract, monkeypatch):
    """Failure-without-fix: with the final scrub neutered the leak is real."""
    monkeypatch.setattr(runner_module, "_scrub_deep", lambda node, secrets: node)
    dumped = json.dumps(_run("G15", transport, contract).to_json_dict())
    assert API_KEY in dumped


def test_lifecycle_update_expectation_failure_does_not_quote_the_secret(transport, contract):
    result = _run("G14", transport, contract)
    assert "update:" in result.error
    assert API_KEY not in result.error


def test_a_huge_response_body_is_validated_but_stored_truncated():
    from vqa.execution.transport import Response

    huge = {"blob": "x" * 400_000}

    class Big:
        def send(self, *a, **k):
            return Response(200, {}, huge, 1)

    from vqa.contract import ContractModel, Operation, ResponseSpec

    op = Operation("getBlob", "GET", "/blob", responses={"200": ResponseSpec("200")})
    result = run_test(
        {"test_id": "getBlob.x", "operation_id": "getBlob", "rule": "G2", "expected_status": 404, "request": {},
         "metadata": {}},
        ContractModel("", (op,)), ResourcesConfig(), QAData(), Big(), "run", [],
    )
    assert result.response["body"]["__truncated__"].startswith("400")
    assert len(json.dumps(result.to_json_dict())) < 20_000
