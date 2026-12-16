"""Part 1 of the client-settable-id fix must apply everywhere the engine
builds a create request DIRECTLY (not through a named fixture): the
standalone G1 happy-path test for the create operation itself, G8
idempotency, and G14 lifecycle. A real live-Petstore run surfaced this gap:
FixtureBuilder alone was not enough, because `_run_lifecycle_case` builds
its own create request and never went through FixtureBuilder."""

from types import SimpleNamespace

import pytest

from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, Parameter, ResponseSpec
from vqa.execution import runner as runner_module
from vqa.execution.runner import run_test
from vqa.execution.transport import Response

ID = Parameter("petId", "path", True, {"type": "integer"})
BODY = {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}, "required": ["name"]}


class Recorder:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def send(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs.get("json_body")))
        return self.handler(method, path, kwargs.get("json_body"))


def _resp(status=200, body=None):
    return Response(status=status, headers={}, body=body, elapsed_ms=1)


def _contract():
    return ContractModel("", (
        Operation("addPet", "POST", "/pet", request_body_schema=BODY, request_body_required=True,
                  request_body_content_type="application/json", responses={"200": ResponseSpec("200")}),
        Operation("getPetById", "GET", "/pet/{petId}", parameters=(ID,),
                  responses={"200": ResponseSpec("200"), "404": ResponseSpec("404")}),
        Operation("deletePet", "DELETE", "/pet/{petId}", parameters=(ID,),
                  responses={"200": ResponseSpec("200")}),
    ))


def _resources():
    return ResourcesConfig.model_validate({"resources": {"pet": {
        "created_by": ["addPet"], "id": "$.id",
        "read": {"operation": "getPetById", "path": {"petId": "{id}"}},
        "cleanup": {"operation": "deletePet", "path": {"petId": "{id}"}},
        "generated_id": {"field": "id", "kind": "integer"},
        "lifecycle": {"not_found_status": 404},
    }}})


@pytest.fixture(autouse=True)
def _no_openapi_runtime(monkeypatch):
    monkeypatch.setattr(runner_module, "check_contract", lambda *a, **k: SimpleNamespace(passed=True, reason=None))


def test_g1_happy_path_for_the_create_operation_sends_the_generated_id():
    """Mirrors what the live Petstore demo actually needs: the create
    response here never echoes any id, exactly like the real backend's
    quirky behavior Govi Testing Engine's probe uncovered -- the fix must not depend on it."""
    seen_bodies = []
    state = {"deleted": False}

    def handler(method, path, body):
        seen_bodies.append((method, path, body))
        if method == "POST":
            return _resp(200, {"status": "created"})  # deliberately no id in the response
        if method == "DELETE":
            state["deleted"] = True
            return _resp(200, {})
        return _resp(404) if state["deleted"] else _resp(200, {})

    result = run_test(
        {"test_id": "addPet.happy", "operation_id": "addPet", "rule": "G1",
         "request": {"path": {}, "query": {}, "headers": {}, "body": {"name": "doggie"}}, "expected_status": 200},
        _contract(), _resources(), QAData(), Recorder(handler), "run", [],
    )
    assert result.status == "Pass", result.error
    create_calls = [c for c in seen_bodies if c[0] == "POST"]
    assert len(create_calls) == 1
    sent_id = create_calls[0][2]["id"]
    assert isinstance(sent_id, int) and sent_id >= 900_000_000_000


def test_g14_lifecycle_builds_its_own_create_request_but_still_gets_the_generated_id():
    """The exact gap found live: G14 never calls FixtureBuilder, so without
    wiring inject_generated_id into _run_lifecycle_case directly, this test
    would send a create request with no id at all."""
    state = {"created_id": None, "deleted": False}

    def handler(method, path, body):
        if method == "POST":
            state["created_id"] = body["id"]
            return _resp(200, {"status": "created"})  # no id echoed back
        if method == "DELETE":
            assert path == f"/pet/{state['created_id']}"
            state["deleted"] = True
            return _resp(200, {})
        # GET
        if state["deleted"]:
            return _resp(404)
        assert path == f"/pet/{state['created_id']}"
        return _resp(200, {"id": state["created_id"]})

    result = run_test(
        {"test_id": "pet.lifecycle", "operation_id": "addPet", "rule": "G14", "request": {},
         "metadata": {"kind": "lifecycle", "resource_name": "pet"}},
        _contract(), _resources(), QAData(common={"addPet": {"body.name": "doggie"}}),
        Recorder(handler), "run", [],
    )
    assert result.status == "Pass", result.error
    assert isinstance(state["created_id"], int) and state["created_id"] >= 900_000_000_000
    assert state["deleted"]


def test_g8_idempotency_sends_the_same_generated_id_both_times():
    bodies = []
    state = {"deleted": False}

    def handler(method, path, body):
        if method == "POST":
            bodies.append(body["id"])
            return _resp(200 if len(bodies) == 1 else 409, {"status": "created"})
        if method == "DELETE":
            state["deleted"] = True
            return _resp(200, {})
        return _resp(404) if state["deleted"] else _resp(200, {})

    result = run_test(
        {
            "test_id": "addPet.idempotent", "operation_id": "addPet", "rule": "G8",
            "request": {"path": {}, "query": {}, "headers": {}, "body": {"name": "doggie"}},
            "expected_status": 409,
            "metadata": {"kind": "idempotency", "first_call_expected_status": 200},
        },
        _contract(), _resources(), QAData(), Recorder(handler), "run", [],
    )
    assert result.status == "Pass", result.error
    assert len(bodies) == 2
    assert bodies[0] == bodies[1]  # the exact same generated id both times


def test_a_malformed_non_dict_body_is_never_touched():
    """G6 ('body.wrong_type'/'body.null') and G12 ('malformed.*') deliberately
    send a non-object body (a string, or None) to test the API's own
    rejection of it. inject_generated_id must never try to set a field on
    something that isn't a dict -- that used to raise TypeError."""
    seen = []

    def handler(method, path, body):
        seen.append(body)
        return _resp(400, {"status": "bad"})

    for bad_body in ("not even json", None, ["a", "list"]):
        result = run_test(
            {"test_id": "addPet.invalid.body.wrong_type", "operation_id": "addPet", "rule": "G6",
             "request": {"path": {}, "query": {}, "headers": {}, "body": bad_body},
             "expected_status": 400},
            _contract(), _resources(), QAData(), Recorder(handler), "run", [],
        )
        # The point: no TypeError from trying to set a dict key on a
        # non-dict body -- it must reach the API exactly as sent (whatever
        # shape execute() itself normally gives wrong-typed bodies).
        assert result.status == "Pass", result.error
    assert len(seen) == 3


def test_a_deliberately_invalid_id_value_is_never_clobbered():
    """G6-shaped case: the test deliberately set body.id to a bad value --
    inject_generated_id must never override a field the test itself set."""
    seen = []

    def handler(method, path, body):
        seen.append(body)
        return _resp(400, {"status": "bad"})

    result = run_test(
        {"test_id": "addPet.invalid.body.id.wrong_type", "operation_id": "addPet", "rule": "G6",
         "request": {"path": {}, "query": {}, "headers": {}, "body": {"name": "doggie", "id": "not-an-int"}},
         "expected_status": 400},
        _contract(), _resources(), QAData(), Recorder(handler), "run", [],
    )
    assert result.status == "Pass", result.error
    assert seen[0]["id"] == "not-an-int"
