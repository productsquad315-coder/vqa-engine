from pathlib import Path

from vqa.baseline import QAData
from vqa.config import ResourcesConfig
from vqa.contract import load_contract
from vqa.execution.transport import Response, TransportError
from vqa.validation.workflow import run_cleanup, run_workflow

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _contract():
    return load_contract(FIXTURE_SPEC)


def test_workflow_passes_through_and_captures_save(monkeypatch):
    contract = _contract()
    calls = []

    def fake_send(operation, request):
        calls.append((operation.operation_id, request))
        if operation.operation_id == "createWidget":
            return Response(201, {}, {"widget_id": "w1", "app_id": "a", "status": "draft"}, 5)
        if operation.operation_id == "patchWidget":
            return Response(200, {}, {"widget_id": "w1", "app_id": "a", "status": "active"}, 5)
        raise AssertionError("unexpected operation")

    steps = [
        {"operation": "createWidget", "save": {"id": "$.widget_id"}},
        {
            "operation": "patchWidget",
            "path": {"widget_id": "${id}"},
            "body": {"action": "activate"},
            "expect": {"status": 200, "body": {"status": "active"}},
        },
    ]
    result = run_workflow(steps, contract, ResourcesConfig(), QAData(), fake_send, "run-1")

    assert result.status == "Pass"
    assert result.saved_values == {"id": "w1"}
    assert calls[1][1]["path"]["widget_id"] == "w1"  # ${id} resolved from step 1


def test_workflow_step2_failure_still_captures_step1_binding_for_cleanup():
    contract = _contract()

    def fake_send(operation, request):
        if operation.operation_id == "createWidget":
            return Response(201, {}, {"widget_id": "w1", "app_id": "a", "status": "draft"}, 5)
        if operation.operation_id == "patchWidget":
            return Response(409, {}, {"error_code": "CONFLICT"}, 5)  # unexpected -- step fails
        raise AssertionError("unexpected operation")

    steps = [
        {"operation": "createWidget", "save": {"id": "$.widget_id"}},
        {
            "operation": "patchWidget",
            "path": {"widget_id": "${id}"},
            "body": {"action": "activate"},
            "expect": {"status": 200},  # doesn't match the actual 409
        },
    ]
    result = run_workflow(steps, contract, ResourcesConfig(), QAData(), fake_send, "run-1")

    assert result.status == "Fail"
    assert result.saved_values == {"id": "w1"}  # captured before the failing step
    assert not result.steps[-1].check_result.passed

    # Cleanup must still be attemptable using the captured binding.
    cleanup_calls = []

    def cleanup_send(operation, request):
        cleanup_calls.append((operation.operation_id, request))
        return Response(204, {}, None, 5)

    error = run_cleanup(
        {"operation": "deleteWidget", "path": {"widget_id": "${id}"}},
        result.saved_values,
        contract,
        cleanup_send,
        "run-1",
    )
    assert error is None
    assert cleanup_calls[0][1]["path"]["widget_id"] == "w1"


def test_failed_expectation_stops_downstream_steps():
    contract = _contract()
    calls = []

    def fake_send(operation, request):
        calls.append(operation.operation_id)
        if operation.operation_id == "createWidget":
            return Response(201, {}, {"widget_id": "w1", "app_id": "a", "status": "draft"}, 5)
        if operation.operation_id == "patchWidget":
            return Response(409, {}, {"error_code": "CONFLICT", "message": "no"}, 5)
        raise AssertionError("downstream read must not execute")

    steps = [
        {"operation": "createWidget", "save": {"id": "$.widget_id"}},
        {"operation": "patchWidget", "path": {"widget_id": "${id}"},
         "body": {"action": "activate"}, "expect": {"status": 200}},
        {"operation": "getWidget", "path": {"widget_id": "${id}"}},
    ]
    result = run_workflow(steps, contract, ResourcesConfig(), QAData(), fake_send, "run-1")
    assert result.status == "Fail"
    assert calls == ["createWidget", "patchWidget"]
    assert len(result.steps) == 2


def test_contract_failure_stops_downstream_steps():
    from vqa.validation.model import CheckResult

    contract = _contract()
    calls = []

    def fake_send(operation, request):
        calls.append(operation.operation_id)
        return Response(201, {}, {"widget_id": "w1"}, 5)

    def reject_contract(operation, request, response):
        return CheckResult(False, reason="response schema mismatch"), None

    result = run_workflow(
        [{"operation": "createWidget"}, {"operation": "healthCheck"}],
        contract, ResourcesConfig(), QAData(), fake_send, "run-1",
        validate_response=reject_contract,
    )
    assert result.status == "Fail"
    assert calls == ["createWidget"]
    assert result.steps[0].contract_result.reason == "response schema mismatch"


def test_workflow_transport_error_marks_fail_and_stops():
    contract = _contract()

    def fake_send(operation, request):
        raise TransportError("connection refused")

    steps = [{"operation": "createWidget"}]
    result = run_workflow(steps, contract, ResourcesConfig(), QAData(), fake_send, "run-1")
    assert result.status == "Fail"
    assert len(result.steps) == 1
    assert "connection refused" in result.steps[0].error


def test_run_cleanup_is_a_noop_with_no_cleanup_defined():
    contract = _contract()
    assert run_cleanup(None, {}, contract, lambda op, req: None, "run-1") is None


def test_run_cleanup_reports_failure_without_swallowing_it():
    contract = _contract()

    def failing_send(operation, request):
        raise TransportError("boom")

    error = run_cleanup({"operation": "deleteWidget", "path": {"widget_id": "w1"}}, {}, contract, failing_send, "run-1")
    assert error is not None
    assert "boom" in error
