"""G12 -- malformed body: a request body that isn't valid JSON at all."""

from pathlib import Path

from vqa.baseline import QAData, build_baseline
from vqa.config import ResourcesConfig
from vqa.contract import load_contract
from vqa.contract.model import Operation, ResponseSpec
from vqa.execution.runner import run_test
from vqa.execution.transport import Response
from vqa.rules import malformed_body
from vqa.validation.expectation import check_expectation

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _baseline(op_id, resources=None):
    contract = load_contract(FIXTURE_SPEC)
    op = contract.get(op_id)
    return contract, op, build_baseline(op, QAData(), resources or ResourcesConfig())


def test_two_variants_generated_for_an_operation_with_a_json_body():
    _, op, baseline = _baseline("createWidget")
    result = malformed_body.generate(op, baseline)
    assert [t.test_id for t in result.tests] == [
        "createWidget.malformed.truncated",
        "createWidget.malformed.not_json",
    ]
    assert all(t.rule == "G12" for t in result.tests)


def test_payloads_really_are_not_valid_json():
    import json

    import pytest

    _, op, baseline = _baseline("createWidget")
    for test in malformed_body.generate(op, baseline).tests:
        with pytest.raises(json.JSONDecodeError):
            json.loads(test.request["body"])


def test_json_content_type_is_declared_so_only_the_bytes_are_wrong():
    _, op, baseline = _baseline("createWidget")
    for test in malformed_body.generate(op, baseline).tests:
        assert test.request["headers"]["Content-Type"] == "application/json"


def test_expectation_is_a_client_error_class_not_one_exact_code():
    _, op, baseline = _baseline("createWidget")
    for test in malformed_body.generate(op, baseline).tests:
        assert test.metadata["expect"] == {"status_range": [400, 499]}
        assert test.expected_status is None


def test_operation_without_a_request_body_gets_nothing():
    _, op, baseline = _baseline("healthCheck")
    assert malformed_body.generate(op, baseline).tests == []


def test_non_json_request_body_is_skipped():
    op = Operation(
        operation_id="upload",
        method="POST",
        path="/upload",
        request_body_schema={"type": "object"},
        request_body_content_type="multipart/form-data",
        responses={"201": ResponseSpec("201")},
    )
    baseline = build_baseline(op, QAData(), ResourcesConfig())
    assert malformed_body.generate(op, baseline).tests == []


def test_blocked_baseline_still_yields_blocked_tests_not_silence():
    resources = ResourcesConfig()  # patchWidget needs a bound path fixture -> blocked
    _, op, baseline = _baseline("patchWidget", resources)
    assert baseline.blocked
    tests = malformed_body.generate(op, baseline).tests
    assert len(tests) == 2 and all(t.blocked for t in tests)


# -- the status-range expectation ------------------------------------------


def _resp(status):
    return Response(status=status, headers={}, body=None, elapsed_ms=1.0)


def test_status_range_passes_inside_and_fails_outside():
    expect = {"status_range": [400, 499]}
    assert check_expectation(expect, _resp(400)).passed
    assert check_expectation(expect, _resp(422)).passed
    assert check_expectation(expect, _resp(499)).passed
    for outside in (200, 201, 302, 500, 503):
        result = check_expectation(expect, _resp(outside))
        assert not result.passed
        assert "between 400 and 499" in result.reason


def test_exact_status_expectations_are_unchanged():
    assert check_expectation({"status": 201}, _resp(201)).passed
    assert not check_expectation({"status": 201}, _resp(200)).passed


# -- end to end through the runner, with a stub server ------------------------


class _StubTransport:
    def __init__(self, status, body=None):
        self.status = status
        self.body = body
        self.sent = []

    def send(self, method, path, *, headers=None, query=None, json_body=None, timeout_ms=30_000):
        self.sent.append({"method": method, "headers": headers, "body": json_body})
        return Response(
            status=self.status,
            headers={"content-type": "application/json"},
            body=self.body,
            elapsed_ms=1.0,
        )


def _run(status, body=None):
    contract, op, baseline = _baseline("createWidget")
    test_def = malformed_body.generate(op, baseline).tests[0].to_json_dict()
    transport = _StubTransport(status, body)
    result = run_test(
        test_def, contract, ResourcesConfig(), QAData(), transport, "run1", [], extra_headers={}
    )
    return result, transport


def test_a_server_that_accepts_garbage_is_a_fail():
    result, transport = _run(201, {"widget_id": "w1", "app_id": "a", "status": "draft"})
    assert result.status == "Fail"
    assert "between 400 and 499" in result.error
    assert transport.sent[0]["body"] == '{"broken": '  # the garbage really was what got sent


def test_a_server_that_crashes_on_garbage_is_a_fail():
    result, _ = _run(500, {"error_code": "X", "message": "boom"})
    assert result.status == "Fail"


def test_a_server_that_rejects_garbage_with_a_documented_client_error_passes():
    result, _ = _run(422, {"error_code": "VALIDATION_ERROR", "message": "bad json"})
    assert result.status == "Pass", result.error
