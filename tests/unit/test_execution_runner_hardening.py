"""Regression tests for the runner's less-travelled paths: markers that must
never reach the wire, resources that must never be left behind, and secrets
that must never survive into a result's free text."""

import pytest

from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, Parameter, ResponseSpec
from vqa.execution import runner as runner_module
from vqa.execution.runner import run_test
from vqa.execution.transport import Response


class Recorder:
    """A transport stub: `handler(method, path, kwargs)` returns the Response."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def send(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        return self.handler(method, path, kwargs)


def _resp(status=200, body=None, headers=None):
    return Response(status=status, headers=headers or {}, body=body, elapsed_ms=1)


_NAME_SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}


def _widget_contract(extra=()):
    return ContractModel("", (
        Operation("createWidget", "POST", "/widgets", request_body_schema=_NAME_SCHEMA,
                  request_body_required=True, request_body_content_type="application/json",
                  responses={"201": ResponseSpec("201")}),
        Operation("getWidget", "GET", "/widgets/{widget_id}", responses={"200": ResponseSpec("200"), "404": ResponseSpec("404")}),
        Operation("deleteWidget", "DELETE", "/widgets/{widget_id}", responses={"204": ResponseSpec("204")}),
        *extra,
    ))


def _widget_resources(**extra):
    return ResourcesConfig.model_validate({
        "resources": {"widget": {
            "created_by": ["createWidget"], "id": "$.widget_id",
            "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
            "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
            "lifecycle": {"not_found_status": 404},
        }},
        **extra,
    })


def test_lifecycle_resolves_run_id_in_qa_data_before_sending():
    created = {"deleted": False}

    def handler(method, path, kwargs):
        if method == "POST":
            return _resp(201, {"widget_id": "w1"})
        if method == "DELETE":
            created["deleted"] = True
            return _resp(204)
        return _resp(404) if created["deleted"] else _resp(200, {"widget_id": "w1"})

    transport = Recorder(handler)
    result = run_test(
        {"test_id": "widget.lifecycle", "operation_id": "createWidget", "rule": "G14", "request": {},
         "metadata": {"kind": "lifecycle", "resource_name": "widget"}},
        _widget_contract(), _widget_resources(), QAData(common={"createWidget": {"body.name": "qa-${run_id}"}}),
        transport, "run-7", [],
    )
    assert result.status == "Pass", result.error
    assert transport.calls[0][2]["json_body"] == {"name": "qa-run-7"}


def test_pagination_refuses_to_send_an_unresolved_fixture_placeholder():
    listing = Operation(
        "listWidgets", "GET", "/widgets",
        parameters=(Parameter("owner", "query", True, {"type": "string"}),),
        responses={"200": ResponseSpec("200")},
    )
    resources = ResourcesConfig.model_validate({
        "fixtures": {"owner_fixture": [{"operation": "listWidgets"}]},
        "bind": {"listWidgets": {"query.owner": "owner_fixture"}},
    })
    transport = Recorder(lambda *a: _resp(200, {"items": []}))
    result = run_test(
        {"test_id": "listWidgets.pagination", "operation_id": "listWidgets", "rule": "G15", "request": {},
         "metadata": {"kind": "pagination", "pagination": {"operation": "listWidgets", "page_parameter": "page"}}},
        ContractModel("", (listing,)), resources, QAData(), transport, "run", [],
    )
    assert result.status == "Blocked"
    assert "<fixture:owner_fixture>" not in str(transport.calls)
    assert transport.calls == []
    assert "owner_fixture" in result.error


def test_a_fixture_step_that_fails_blocks_the_test_instead_of_running_on_wrong_state():
    contract = ContractModel("", (
        Operation("createWidget", "POST", "/widgets", responses={"201": ResponseSpec("201")}),
        Operation("activateWidget", "POST", "/widgets/{widget_id}/activate", responses={"200": ResponseSpec("200")}),
        Operation("getWidget", "GET", "/widgets/{widget_id}", responses={"200": ResponseSpec("200")},
                  parameters=(Parameter("widget_id", "path", True, {"type": "string"}),)),
        Operation("deleteWidget", "DELETE", "/widgets/{widget_id}", responses={"204": ResponseSpec("204")}),
    ))
    resources = ResourcesConfig.model_validate({
        "resources": {"widget": {"created_by": ["createWidget"], "id": "$.widget_id",
                                 "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}}}},
        "fixtures": {"active_widget": [
            {"operation": "createWidget"},
            {"operation": "activateWidget", "path": {"widget_id": "<fixture:active_widget>"}},
        ]},
        "bind": {"getWidget": {"path.widget_id": "active_widget"}},
    })

    def handler(method, path, kwargs):
        if method == "POST" and path == "/widgets":
            return _resp(201, {"widget_id": "w1"})
        if path.endswith("/activate"):
            return _resp(500, {"error": "boom"})
        return _resp(204) if method == "DELETE" else _resp(200, {})

    transport = Recorder(handler)
    result = run_test(
        {"test_id": "getWidget.happy", "operation_id": "getWidget", "rule": "G1",
         "request": {"path": {"widget_id": "<fixture:active_widget>"}, "query": {}, "headers": {}, "body": None},
         "expected_status": 200},
        contract, resources, QAData(), transport, "run", [],
    )
    assert result.status == "Blocked"
    assert "HTTP 500" in result.error
    assert ("DELETE", "/widgets/w1") in [(m, p) for m, p, _ in transport.calls]  # the half-built widget is cleaned
    assert not any(m == "GET" for m, _, _ in transport.calls)


def test_fixture_requests_resolve_run_id_too():
    contract = _widget_contract(extra=(
        Operation("listThings", "GET", "/things", parameters=(Parameter("widget_id", "query", True, {"type": "string"}),),
                  responses={"200": ResponseSpec("200")}),
    ))
    resources = _widget_resources(**{
        "fixtures": {"w": [{"operation": "createWidget"}]},
        "bind": {"listThings": {"query.widget_id": "w"}},
    })

    def handler(method, path, kwargs):
        if method == "POST":
            return _resp(201, {"widget_id": "w1"})
        return _resp(204) if method == "DELETE" else _resp(200, {})

    transport = Recorder(handler)
    run_test(
        {"test_id": "listThings.happy", "operation_id": "listThings", "rule": "G1",
         "request": {"path": {}, "query": {"widget_id": "<fixture:w>"}, "headers": {}, "body": None},
         "expected_status": 200},
        contract, resources, QAData(common={"createWidget": {"body.name": "qa-${run_id}"}}), transport, "run-9", [],
    )
    assert transport.calls[0][2]["json_body"] == {"name": "qa-run-9"}


def test_a_failed_workflow_exception_still_cleans_up_what_it_created(monkeypatch):
    def handler(method, path, kwargs):
        if method == "POST":
            return _resp(201, {"widget_id": "w1"})
        return _resp(204)

    def exploding_run_workflow(steps, contract, resources, qa_data, send, run_id, **kwargs):
        send(contract.get("createWidget"), {"path": {}, "query": {}, "headers": {}, "body": {"name": "x"}})
        raise RuntimeError("engine bug mid-workflow")

    monkeypatch.setattr(runner_module, "run_workflow", exploding_run_workflow)
    transport = Recorder(handler)
    with pytest.raises(RuntimeError):
        run_test(
            {"test_id": "wf", "operation_id": "createWidget", "rule": "declared_case", "request": {},
             "metadata": {"kind": "workflow", "workflow_steps": [{"operation": "createWidget"}]}},
            _widget_contract(), _widget_resources(), QAData(), transport, "run", [],
        )
    assert ("DELETE", "/widgets/w1") in [(m, p) for m, p, _ in transport.calls]


def test_an_injected_failure_that_unexpectedly_succeeds_is_still_cleaned_up():
    contract = ContractModel("", (
        Operation("createWidget", "POST", "/widgets", responses={"201": ResponseSpec("201")}),
        Operation("createPart", "POST", "/parts", request_body_schema={
            "type": "object", "properties": {"size": {"type": "integer"}}}, request_body_content_type="application/json",
            responses={"201": ResponseSpec("201")}),
        Operation("deleteWidget", "DELETE", "/widgets/{widget_id}", responses={"204": ResponseSpec("204")}),
        Operation("deletePart", "DELETE", "/parts/{part_id}", responses={"204": ResponseSpec("204")}),
    ))
    resources = ResourcesConfig.model_validate({
        "resources": {
            "widget": {"created_by": ["createWidget"], "id": "$.widget_id",
                       "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}}},
            "part": {"created_by": ["createPart"], "id": "$.part_id",
                     "cleanup": {"operation": "deletePart", "path": {"part_id": "{id}"}}},
        },
        "fixtures": {"kit": [{"operation": "createWidget"}, {"operation": "createPart"}]},
        "transactional_integrity": {"kit": {"after_step": 0, "override": {"body": {"size": -1}}}},
    })

    def handler(method, path, kwargs):
        if method == "POST" and path == "/widgets":
            return _resp(201, {"widget_id": "w1"})
        if method == "POST":
            return _resp(201, {"part_id": "p1"})  # even the invalid override "works"
        return _resp(204)

    transport = Recorder(handler)
    result = run_test(
        {"test_id": "kit.partial", "operation_id": "createPart", "rule": "G9", "request": {},
         "metadata": {"kind": "partial_failure", "fixture_name": "kit"}},
        contract, resources, QAData(), transport, "run", [],
    )
    assert result.status == "Fail"
    assert ("DELETE", "/parts/p1") in [(m, p) for m, p, _ in transport.calls]


def test_method_enforcement_refuses_a_mutating_probe_at_an_unpinned_id():
    getter = Operation("getWidget", "GET", "/widgets/{widget_id}",
                       parameters=(Parameter("widget_id", "path", True, {"type": "string"}),),
                       responses={"200": ResponseSpec("200")})
    transport = Recorder(lambda *a: _resp(200))
    result = run_test(
        {"test_id": "getWidget.method_enforcement.delete", "operation_id": "getWidget", "rule": "G20", "request": {},
         "metadata": {"kind": "method_enforcement",
                      "method_enforcement": {"operation": "getWidget", "method": "DELETE"}}},
        ContractModel("", (getter,)), ResourcesConfig(), QAData(common={"getWidget": {"path.widget_id": "abc"}}),
        transport, "run", [],
    )
    assert result.status == "Blocked"
    assert transport.calls == []


def test_rate_limit_waits_for_retry_after_before_retrying(monkeypatch):
    sleeps = []
    monkeypatch.setattr(runner_module.time, "sleep", sleeps.append)
    op = Operation("search", "GET", "/search", responses={"200": ResponseSpec("200"), "429": ResponseSpec("429")})
    responses = iter([_resp(429, {}, {"Retry-After": "3"}), _resp(200, {})])
    result = run_test(
        {"test_id": "search.rate_limit", "operation_id": "search", "rule": "G17", "request": {},
         "metadata": {"kind": "rate_limit", "rate_limit": {"operation": "search"}}},
        ContractModel("", (op,)), ResourcesConfig(), QAData(), Recorder(lambda *a: next(responses)), "run", [],
    )
    assert result.status == "Pass"
    assert sleeps == [3.0]


def test_collection_with_null_sort_values_is_a_failure_not_a_crash():
    op = Operation("listWidgets", "GET", "/widgets", responses={"200": ResponseSpec("200")})
    body = {"items": [{"id": 1, "at": None}, {"id": 2, "at": "b"}]}
    result = run_test(
        {"test_id": "listWidgets.collection", "operation_id": "listWidgets", "rule": "G18", "request": {},
         "metadata": {"kind": "collection_invariants", "collection": {
             "operation": "listWidgets", "sort_field_path": "$.at"}}},
        ContractModel("", (op,)), ResourcesConfig(), QAData(), Recorder(lambda *a: _resp(200, body)), "run", [],
    )
    assert result.status == "Fail"
    assert "comparable" in result.error


def test_async_job_start_that_creates_a_resource_is_cleaned_up():
    contract = ContractModel("", (
        Operation("startExport", "POST", "/exports", responses={"202": ResponseSpec("202")}),
        Operation("getExport", "GET", "/exports/{job_id}", responses={"200": ResponseSpec("200")}),
        Operation("deleteExport", "DELETE", "/exports/{export_id}", responses={"204": ResponseSpec("204")}),
    ))
    resources = ResourcesConfig.model_validate({"resources": {"export": {
        "created_by": ["startExport"], "id": "$.job_id",
        "cleanup": {"operation": "deleteExport", "path": {"export_id": "{id}"}}}}})

    def handler(method, path, kwargs):
        if method == "POST":
            return _resp(202, {"job_id": "j1"})
        if method == "DELETE":
            return _resp(204)
        return _resp(200, {"status": "done"})

    transport = Recorder(handler)
    result = run_test(
        {"test_id": "startExport.async_job", "operation_id": "startExport", "rule": "G16", "request": {},
         "metadata": {"kind": "async_job", "async_job": {
             "start_operation": "startExport", "job_id_path": "$.job_id",
             "poll": {"operation": "getExport", "path": {"job_id": "{id}"}},
             "status_path": "$.status", "success_statuses": ["done"]}}},
        contract, resources, QAData(), transport, "run", [],
    )
    assert result.status == "Pass", result.error
    assert ("DELETE", "/exports/j1") in [(m, p) for m, p, _ in transport.calls]


def test_a_secret_the_response_echoes_is_scrubbed_from_the_failure_reason(monkeypatch):
    from vqa.validation import CheckResult

    monkeypatch.setattr(runner_module, "check_contract", lambda *a, **k: CheckResult.ok())
    op = Operation("getSession", "GET", "/session", responses={"200": ResponseSpec("200")})
    result = run_test(
        {"test_id": "getSession.declared", "operation_id": "getSession", "rule": "declared_case", "request": {
            "path": {}, "query": {}, "headers": {}, "body": None}, "expected_status": 200,
         "metadata": {"expect": {"status": 200, "body": {"user": "alice"}}}},
        ContractModel("", (op,)), ResourcesConfig(), QAData(),
        Recorder(lambda *a: _resp(200, {"user": "mallory", "token": "eyJhbGciOiJIUzI1NiJ9.SECRETVALUE"})),
        "run", [],
    )
    assert result.status == "Fail"
    assert "mallory" in result.error
    assert "SECRETVALUE" not in str(result.to_json_dict())


def test_a_secret_quoted_in_a_failed_expectation_on_a_sensitive_field_is_scrubbed(monkeypatch):
    from vqa.validation import CheckResult

    monkeypatch.setattr(runner_module, "check_contract", lambda *a, **k: CheckResult.ok())
    op = Operation("getSession", "GET", "/session", responses={"200": ResponseSpec("200")})
    result = run_test(
        {"test_id": "getSession.declared", "operation_id": "getSession", "rule": "declared_case", "request": {
            "path": {}, "query": {}, "headers": {}, "body": None}, "expected_status": 200,
         "metadata": {"expect": {"status": 200, "body": {"token": "something-else"}}}},
        ContractModel("", (op,)), ResourcesConfig(), QAData(),
        Recorder(lambda *a: _resp(200, {"token": "eyJhbGciOiJIUzI1NiJ9.SECRETVALUE"})),
        "run", [],
    )
    assert result.status == "Fail"
    assert "SECRETVALUE" not in str(result.to_json_dict())
