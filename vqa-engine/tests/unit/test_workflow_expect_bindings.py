"""Covers a real gap found while authoring the ScendQR audit-chain case: a
workflow step's `expect` block had no way to reference an EARLIER step's
saved value (e.g. "this event's previous_event_id equals the first event's
event_id"), which is exactly the audit-chain case the build doc describes.
"""

from pathlib import Path

from vqa.baseline import QAData
from vqa.config import ResourcesConfig
from vqa.contract import load_contract
from vqa.execution.transport import Response
from vqa.validation.workflow import run_workflow

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def test_expect_block_can_reference_an_earlier_steps_saved_value():
    contract = load_contract(FIXTURE_SPEC)

    def fake_send(operation, request):
        if operation.operation_id == "createWidget":
            return Response(201, {}, {"widget_id": "w1", "app_id": "a", "status": "draft"}, 5)
        if operation.operation_id == "getWidgetAudit":
            return Response(
                200,
                {},
                {"events": [{"event_id": "e1", "previous_event_id": None}]},
                5,
            )
        raise AssertionError("unexpected operation")

    steps = [
        {"operation": "createWidget", "save": {"id": "$.widget_id"}},
        {
            "operation": "getWidgetAudit",
            "path": {"widget_id": "${id}"},
            # References ${id} (from step 1) inside the expect block itself.
            "expect": {"status": 200, "body": {"events": [{"event_id": "${id}"}]}},
        },
    ]
    # Deliberately mismatched on purpose first: "e1" != "w1", to prove the
    # token really was substituted and really is being compared (not just
    # silently ignored/skipped).
    result = run_workflow(steps, contract, ResourcesConfig(), QAData(), fake_send, "run-1")
    assert result.status == "Fail"
    assert not result.steps[-1].check_result.passed


def test_expect_block_binding_passes_when_values_actually_match():
    contract = load_contract(FIXTURE_SPEC)

    def fake_send(operation, request):
        if operation.operation_id == "createWidget":
            return Response(201, {}, {"widget_id": "w1", "app_id": "a", "status": "draft"}, 5)
        if operation.operation_id == "getWidgetAudit":
            return Response(200, {}, {"events": [{"event_id": "w1"}]}, 5)
        raise AssertionError("unexpected operation")

    steps = [
        {"operation": "createWidget", "save": {"id": "$.widget_id"}},
        {
            "operation": "getWidgetAudit",
            "path": {"widget_id": "${id}"},
            "expect": {"status": 200, "body": {"events": [{"event_id": "${id}"}]}},
        },
    ]
    result = run_workflow(steps, contract, ResourcesConfig(), QAData(), fake_send, "run-1")
    assert result.status == "Pass"
