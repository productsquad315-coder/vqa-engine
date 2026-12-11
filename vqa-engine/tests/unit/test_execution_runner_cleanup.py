"""Regression test for a real bug found while pilot-testing against the live
ScendQR API: `revokeCode.happy` (testing revokeCode on a fixture-built code)
legitimately revoked the code (204), but the ledger still held that same
resource from fixture-building, so end-of-test cleanup called revokeCode on
it AGAIN -- a real API correctly rejects double-revoking with 409, which
turned a genuinely passing test into a false Fail via the cleanup step.
"""

from vqa.config import ResourcesConfig
from vqa.contract.model import Operation
from vqa.execution.fixtures import ResourceLedger
from vqa.execution.runner import _drop_self_cleaned_entries
from vqa.execution.transport import Response


def _resources() -> ResourcesConfig:
    return ResourcesConfig.model_validate(
        {
            "resources": {
                "code": {
                    "created_by": ["provisionCode"],
                    "id": "$.code_id",
                    "cleanup": {"operation": "revokeCode", "path": {"code_id": "{id}"}},
                }
            }
        }
    )


def _revoke_code_op() -> Operation:
    return Operation(operation_id="revokeCode", method="DELETE", path="/api/v1/codes/{code_id}")


def test_drops_ledger_entry_the_test_itself_already_cleaned_up():
    resources = _resources()
    ledger = ResourceLedger()
    ledger.record("provisionCode", "code", "code_123")

    request = {"path": {"code_id": "code_123"}, "query": {}, "headers": {}, "body": None}
    response = Response(status=204, headers={}, body=None, elapsed_ms=5)

    _drop_self_cleaned_entries(ledger, resources, _revoke_code_op(), request, response)

    assert ledger.entries == []


def test_keeps_the_entry_if_the_call_failed():
    resources = _resources()
    ledger = ResourceLedger()
    ledger.record("provisionCode", "code", "code_123")

    request = {"path": {"code_id": "code_123"}, "query": {}, "headers": {}, "body": None}
    response = Response(status=409, headers={}, body={"error_code": "CONFLICT"}, elapsed_ms=5)

    _drop_self_cleaned_entries(ledger, resources, _revoke_code_op(), request, response)

    assert len(ledger.entries) == 1  # still needs cleanup -- this call didn't actually revoke it


def test_keeps_unrelated_entries():
    resources = _resources()
    ledger = ResourceLedger()
    ledger.record("provisionCode", "code", "code_123")
    ledger.record("provisionCode", "code", "code_456")  # a different resource

    request = {"path": {"code_id": "code_123"}, "query": {}, "headers": {}, "body": None}
    response = Response(status=204, headers={}, body=None, elapsed_ms=5)

    _drop_self_cleaned_entries(ledger, resources, _revoke_code_op(), request, response)

    assert [e.resource_id for e in ledger.entries] == ["code_456"]


def test_keeps_the_entry_when_a_different_operation_is_under_test():
    resources = _resources()
    ledger = ResourceLedger()
    ledger.record("provisionCode", "code", "code_123")

    get_code_op = Operation(operation_id="getCode", method="GET", path="/api/v1/codes/{code_id}")
    request = {"path": {"code_id": "code_123"}, "query": {}, "headers": {}, "body": None}
    response = Response(status=200, headers={}, body={"code_id": "code_123"}, elapsed_ms=5)

    _drop_self_cleaned_entries(ledger, resources, get_code_op, request, response)

    assert len(ledger.entries) == 1  # getCode isn't code's cleanup operation -- still needs revoking
