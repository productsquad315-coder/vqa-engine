"""Petstore proof, offline: the real petstore-qa/swagger.json is converted and
planned locally, and its requests are sent to a LOCAL echo server -- the public
internet is never touched."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from wire_echo import EchoServer, parse_multipart

from vqa.baseline import QAData, build_baseline
from vqa.config import ResourcesConfig
from vqa.contract import convert_swagger2_with_report, load_contract
from vqa.execution.request_exec import execute
from vqa.execution.transport import Transport

SWAGGER = Path(__file__).parent.parent.parent / "petstore-qa" / "swagger.json"

pytestmark = pytest.mark.skipif(not SWAGGER.is_file(), reason="petstore-qa/swagger.json not present")


@pytest.fixture(scope="module")
def petstore(tmp_path_factory):
    converted, report = convert_swagger2_with_report(json.loads(SWAGGER.read_text(encoding="utf-8")))
    path = tmp_path_factory.mktemp("petstore") / "openapi.json"
    path.write_text(json.dumps(converted), encoding="utf-8")
    return load_contract(path), report


@pytest.fixture(scope="module")
def echo():
    server = EchoServer().start()
    yield server
    server.stop()


def test_petstore_converts_without_blocking_any_operation(petstore):
    contract, report = petstore
    assert report.blocked_operations == []
    assert all(not op.conversion_blocking for op in contract.operations)


def test_upload_file_plans_and_sends_a_real_multipart_request(petstore, echo):
    contract, _ = petstore
    operation = contract.get("uploadFile")
    baseline = build_baseline(operation, QAData(common={"uploadFile": {"path.petId": 1}}), ResourcesConfig())
    assert not baseline.blocked and baseline.synthesized_upload is True
    request = {"path": baseline.path, "query": baseline.query, "headers": baseline.headers, "body": baseline.body}
    with Transport(echo.base_url) as transport:
        response = execute(transport, operation, request)
    assert response.status == 200
    received = echo.last
    assert received.path == "/pet/1/uploadImage"
    parts = parse_multipart(received.header("Content-Type"), received.body)
    assert [(p["name"], p["filename"], p["content_type"], p["data"]) for p in parts] == [
        ("file", "vqa-upload.txt", "text/plain", b"vqa-upload"),
    ]


def test_petstore_array_parameters_appear_exactly_in_wire_form(petstore, echo):
    contract, _ = petstore
    with Transport(echo.base_url) as transport:
        execute(transport, contract.get("findPetsByStatus"), {"query": {"status": ["available", "sold"]}})
        assert echo.last.query == "status=available&status=sold"
        execute(transport, contract.get("findPetsByTags"), {"query": {"tags": ["a b", "c"]}})
        assert echo.last.query == "tags=a%20b&tags=c"
        assert echo.last.header("Accept") == "application/json"


def test_petstore_urlencoded_form_is_sent_as_a_real_form(petstore, echo):
    contract, _ = petstore
    operation = contract.get("updatePetWithForm")
    with Transport(echo.base_url) as transport:
        execute(transport, operation, {"path": {"petId": 7}, "body": {"name": "Rex Jr", "status": "sold"}})
    assert echo.last.path == "/pet/7"
    assert echo.last.header("Content-Type") == "application/x-www-form-urlencoded"
    assert echo.last.body == b"name=Rex+Jr&status=sold"
