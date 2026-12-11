"""The runner journals every created resource and its cleanup outcome."""

from types import SimpleNamespace

import pytest

from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, Parameter, ResponseSpec
from vqa.execution import runner as runner_module
from vqa.execution.ledger_journal import LedgerJournal, configure_ledger_journal, read_events
from vqa.execution.runner import run_test
from vqa.execution.transport import RequestConstructionError, Response
from vqa.resource_integrity import evaluate_resource_integrity

ID = Parameter("widget_id", "path", True, {"type": "string"})
BODY = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}


class Recorder:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def send(self, method, path, **kwargs):
        self.calls.append((method, path))
        return self.handler(method, path)


def _resp(status=200, body=None):
    return Response(status=status, headers={}, body=body, elapsed_ms=1)


def _contract():
    return ContractModel("", (
        Operation("createWidget", "POST", "/widgets", request_body_schema=BODY, request_body_required=True,
                  request_body_content_type="application/json", responses={"201": ResponseSpec("201")}),
        Operation("getWidget", "GET", "/widgets/{widget_id}", parameters=(ID,),
                  responses={"200": ResponseSpec("200"), "404": ResponseSpec("404")}),
        Operation("deleteWidget", "DELETE", "/widgets/{widget_id}", parameters=(ID,),
                  responses={"204": ResponseSpec("204")}),
    ))


def _resources(lifecycle=True):
    return ResourcesConfig.model_validate({"resources": {"widget": {
        "created_by": ["createWidget"], "id": "$.widget_id",
        "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
        "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
        **({"lifecycle": {"not_found_status": 404}} if lifecycle else {}),
    }}})


@pytest.fixture(autouse=True)
def _no_openapi_runtime(monkeypatch):
    """These stub contracts carry no openapi-core instance; G4 is not under test."""
    monkeypatch.setattr(runner_module, "check_contract", lambda *a, **k: SimpleNamespace(passed=True, reason=None))


@pytest.fixture()
def journal(tmp_path):
    configure_ledger_journal(LedgerJournal(tmp_path / "resource-ledger.jsonl"))
    yield tmp_path
    configure_ledger_journal(None)


def _g1(handler, resources=None):
    return run_test(
        {"test_id": "createWidget.happy", "operation_id": "createWidget", "rule": "G1",
         "request": {"path": {}, "query": {}, "headers": {}, "body": {"name": "n"}}, "expected_status": 201},
        _contract(), resources or _resources(), QAData(), Recorder(handler), "run", [],
    )


def _kinds(tmp_path):
    return [e["event"] for e in read_events(tmp_path / "resource-ledger.jsonl")]


def test_g1_create_is_journaled_then_cleaned_and_verified_absent(journal):
    state = {"gone": False}

    def handler(method, path):
        if method == "POST":
            return _resp(201, {"widget_id": "w1"})
        if method == "DELETE":
            state["gone"] = True
            return _resp(204)
        return _resp(404) if state["gone"] else _resp(200, {})

    result = _g1(handler)
    assert result.status == "Pass", result.error
    events = read_events(journal / "resource-ledger.jsonl")
    assert [e["event"] for e in events] == ["created", "cleanup_attempted", "cleanup_succeeded", "absent_verified"]
    assert {e["ref"] for e in events} == {events[0]["ref"]}
    assert events[0]["resource_id"] == "w1" and events[0]["test_id"] is None
    assert evaluate_resource_integrity(journal).passed


def test_a_delete_that_fails_is_journaled_with_status_and_fails_the_gate(journal):
    def handler(method, path):
        return _resp(201, {"widget_id": "w1"}) if method == "POST" else _resp(500)

    result = _g1(handler)
    assert result.status == "Fail" and result.cause == "cleanup"
    failed = [e for e in read_events(journal / "resource-ledger.jsonl") if e["event"] == "cleanup_failed"]
    assert failed[0]["status"] == 500 and "returned 500" in failed[0]["reason"]
    gate = evaluate_resource_integrity(journal)
    assert not gate.passed and "deletion failed" in gate.problems[0]


def test_a_create_whose_response_has_no_id_is_journaled_without_one(journal):
    result = _g1(lambda method, path: _resp(201, {"other": 1}))
    assert result.status == "Fail"
    [created] = read_events(journal / "resource-ledger.jsonl")
    assert created["event"] == "created" and created["resource_id"] is None
    assert evaluate_resource_integrity(journal).problems[0].startswith("missing cleanup id")


def test_a_still_readable_resource_after_cleanup_is_journaled_and_fails_the_test(journal):
    def handler(method, path):
        if method == "POST":
            return _resp(201, {"widget_id": "w1"})
        return _resp(204) if method == "DELETE" else _resp(200, {})  # read still succeeds

    result = _g1(handler)
    assert result.status == "Fail" and "readable" in result.error
    assert _kinds(journal)[-1] == "still_readable"
    assert not evaluate_resource_integrity(journal).passed


def test_resources_without_lifecycle_get_no_extra_absence_read(journal):
    sent = []

    def handler(method, path):
        sent.append(method)
        return _resp(201, {"widget_id": "w1"}) if method == "POST" else _resp(204)

    assert _g1(handler, _resources(lifecycle=False)).status == "Pass"
    assert sent == ["POST", "DELETE"]


def test_lifecycle_case_journals_each_step_under_one_ref(journal):
    state = {"gone": False}

    def handler(method, path):
        if method == "POST":
            return _resp(201, {"widget_id": "w1"})
        if method == "DELETE":
            state["gone"] = True
            return _resp(204)
        return _resp(404) if state["gone"] else _resp(200, {"widget_id": "w1"})

    result = run_test(
        {"test_id": "widget.lifecycle", "operation_id": "createWidget", "rule": "G14", "request": {},
         "metadata": {"kind": "lifecycle", "resource_name": "widget"}},
        _contract(), _resources(), QAData(common={"createWidget": {"body.name": "n"}}),
        Recorder(handler), "run", [],
    )
    assert result.status == "Pass", result.error
    events = read_events(journal / "resource-ledger.jsonl")
    assert [e["event"] for e in events] == ["created", "cleanup_attempted", "cleanup_succeeded", "absent_verified"]
    assert len({e["ref"] for e in events}) == 1
    assert evaluate_resource_integrity(journal).passed


def test_without_a_configured_journal_nothing_is_written_and_results_are_unchanged(tmp_path):
    configure_ledger_journal(None)
    result = _g1(lambda m, p: _resp(201, {"widget_id": "w1"}) if m == "POST" else _resp(204 if m == "DELETE" else 404))
    assert result.status == "Pass", result.error
    assert not list(tmp_path.iterdir())


def test_request_construction_error_is_reported_as_such_not_as_an_api_defect(monkeypatch):
    def refuse(*args, **kwargs):
        raise RequestConstructionError("no wire form for this parameter")

    monkeypatch.setattr(runner_module, "execute", refuse)
    result = run_test(
        {"test_id": "getWidget.happy", "operation_id": "getWidget", "rule": "G1",
         "request": {"path": {"widget_id": "w"}, "query": {}, "headers": {}, "body": None}, "expected_status": 200},
        _contract(), ResourcesConfig.model_validate({}), QAData(), Recorder(lambda m, p: _resp()), "run", [],
    )
    assert result.status == "Blocked" and result.cause == "request construction"
    assert "no wire form" in result.error and result.evidence["request_sent"] is False


def _xml_contract():
    return ContractModel("", (
        Operation("createWidget", "POST", "/widgets", request_body_schema=BODY, request_body_required=True,
                  request_body_content_type="application/xml", responses={"201": ResponseSpec("201")}),
        Operation("deleteWidget", "DELETE", "/widgets/{widget_id}", parameters=(ID,), responses={"204": ResponseSpec("204")}),
    ))


def test_unserializable_xml_body_is_blocked_request_construction_on_the_single_call_path():
    transport = Recorder(lambda m, p: _resp(201, {"widget_id": "w1"}))
    result = run_test(
        {"test_id": "createWidget.happy", "operation_id": "createWidget", "rule": "G1",
         "request": {"path": {}, "query": {}, "headers": {}, "body": {"name": "n"}}, "expected_status": 201},
        _xml_contract(), ResourcesConfig.model_validate({}), QAData(), transport, "run", [],
    )
    assert (result.status, result.cause) == ("Blocked", "request construction")
    assert "createWidget" in result.error and "application/xml" in result.error
    assert transport.calls == []


def test_unserializable_xml_body_is_blocked_on_a_multi_step_path_too():
    resources = ResourcesConfig.model_validate({"resources": {"widget": {
        "created_by": ["createWidget"], "id": "$.widget_id",
        "read": {"operation": "createWidget"}, "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
        "lifecycle": {},
    }}})
    result = run_test(
        {"test_id": "widget.lifecycle", "operation_id": "createWidget", "rule": "G14", "request": {},
         "metadata": {"kind": "lifecycle", "resource_name": "widget"}},
        _xml_contract(), resources, QAData(common={"createWidget": {"body.name": "n"}}),
        Recorder(lambda m, p: _resp(201, {"widget_id": "w1"})), "run", [],
    )
    assert (result.status, result.cause) == ("Blocked", "request construction")
    assert result.status != "Fail" and result.cause != "API behavior"
