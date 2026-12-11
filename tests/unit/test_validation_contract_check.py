import json
from pathlib import Path

from vqa.contract import load_contract
from vqa.execution.transport import Response
from vqa.validation.contract_check import check_contract

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _contract():
    return load_contract(FIXTURE_SPEC)


def test_valid_response_passes():
    contract = _contract()
    op = contract.get("createWidget")
    request = {"path": {}, "query": {}, "headers": {}, "body": {"app_id": "a", "label": "hi", "quantity": 5, "asset_type": "sticker", "metadata": {"note": "n"}}}
    response = Response(status=201, headers={"content-type": "application/json"}, body={"widget_id": "w1", "app_id": "a", "status": "draft"}, elapsed_ms=5)
    result = check_contract(op, request, response, contract)
    assert result.passed


def test_response_violating_schema_reports_exact_field_path():
    contract = _contract()
    op = contract.get("createWidget")
    request = {"path": {}, "query": {}, "headers": {}, "body": {}}
    response = Response(status=201, headers={"content-type": "application/json"}, body={"widget_id": 5, "app_id": "a", "status": "draft"}, elapsed_ms=5)
    result = check_contract(op, request, response, contract)
    assert not result.passed
    assert result.field_path == "body.widget_id"
    assert "not of type 'string'" in result.reason


def test_response_missing_required_field_reports_the_field_name():
    contract = _contract()
    op = contract.get("createWidget")
    request = {"path": {}, "query": {}, "headers": {}, "body": {}}
    response = Response(status=201, headers={"content-type": "application/json"}, body={"widget_id": "w1"}, elapsed_ms=5)
    result = check_contract(op, request, response, contract)
    assert not result.passed
    assert "app_id" in result.reason


def test_undeclared_status_is_a_contract_failure():
    contract = _contract()
    op = contract.get("createWidget")
    request = {"path": {}, "query": {}, "headers": {}, "body": {}}
    response = Response(status=418, headers={"content-type": "application/json"}, body={}, elapsed_ms=5)
    result = check_contract(op, request, response, contract)
    assert not result.passed
    from vqa.validation.model import FailureCategory
    assert result.category == FailureCategory.CONTRACT


def test_bodyless_response_skips_body_check():
    contract = _contract()
    op = contract.get("deleteWidget")
    request = {"path": {"widget_id": "w1"}, "query": {}, "headers": {}, "body": None}
    response = Response(status=204, headers={}, body=None, elapsed_ms=5)
    result = check_contract(op, request, response, contract)
    assert result.passed


def test_wrong_content_type_is_a_contract_failure():
    contract = _contract()
    op = contract.get("createWidget")
    request = {"path": {}, "query": {}, "headers": {}, "body": {}}
    response = Response(status=201, headers={"content-type": "text/plain"}, body=b"not json", elapsed_ms=5)
    result = check_contract(op, request, response, contract)
    assert not result.passed


def test_a_spec_served_under_a_stage_prefix_still_matches(tmp_path):
    """A spec exported from behind something like an AWS API Gateway stage
    commonly declares `servers: [{"url": "/prod"}]` -- the real request
    already lands correctly (Transport handles that separately), but
    openapi-core ALSO matches the request's path against the spec's own
    declared server to pick the right operation. Forgetting that prefix here
    makes a genuinely passing call fail with a confusing "Server not found"
    reason, even though nothing was wrong with the actual HTTP response."""
    spec = json.loads(FIXTURE_SPEC.read_text(encoding="utf-8"))
    spec["servers"] = [{"url": "/prod"}]
    staged_spec_path = tmp_path / "openapi.json"
    staged_spec_path.write_text(json.dumps(spec), encoding="utf-8")

    contract = load_contract(staged_spec_path)
    op = contract.get("createWidget")
    request = {"path": {}, "query": {}, "headers": {}, "body": {"app_id": "a", "label": "hi", "quantity": 5, "asset_type": "sticker", "metadata": {"note": "n"}}}
    response = Response(status=201, headers={"content-type": "application/json"}, body={"widget_id": "w1", "app_id": "a", "status": "draft"}, elapsed_ms=5)

    result = check_contract(op, request, response, contract)
    assert result.passed, result.reason


def test_a_root_server_or_no_server_declared_is_unaffected():
    """The common case (no `servers` entry at all, as every other fixture and
    demo project in this repo has) must behave exactly as before."""
    contract = _contract()
    op = contract.get("createWidget")
    request = {"path": {}, "query": {}, "headers": {}, "body": {"app_id": "a", "label": "hi", "quantity": 5, "asset_type": "sticker", "metadata": {"note": "n"}}}
    response = Response(status=201, headers={"content-type": "application/json"}, body={"widget_id": "w1", "app_id": "a", "status": "draft"}, elapsed_ms=5)
    result = check_contract(op, request, response, contract)
    assert result.passed, result.reason


def test_a_json_content_type_with_an_unparseable_body_is_a_contract_failure():
    contract = _contract()
    op = contract.get("createWidget")
    request = {"path": {}, "query": {}, "headers": {}, "body": {}}
    response = Response(status=201, headers={"content-type": "application/json"}, body="<html>gateway</html>",
                        elapsed_ms=5, json_error="Expecting value: line 1 column 1 (char 0)")
    result = check_contract(op, request, response, contract)
    assert not result.passed
    assert "not valid JSON" in result.reason
