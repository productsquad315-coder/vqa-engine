"""G1 -- Happy path: one test per operation, baseline unchanged."""

from __future__ import annotations

from ..baseline import Baseline
from ..contract import Operation
from .model import RuleResult, SkipRecord, TestDefinition
from .request_ops import baseline_to_request


def generate(operation: Operation, baseline: Baseline) -> RuleResult:
    result = RuleResult()
    statuses = operation.success_statuses

    if len(statuses) == 0:
        result.skips.append(
            SkipRecord(
                rule="G1",
                operation_id=operation.operation_id,
                field=None,
                reason="operation declares no 2xx response",
            )
        )
        return result

    if len(statuses) > 1:
        result.skips.append(
            SkipRecord(
                rule="G1",
                operation_id=operation.operation_id,
                field=None,
                reason=(
                    f"operation declares multiple 2xx statuses {list(statuses)} -- "
                    "needs a QA pick, out of scope for auto-generation"
                ),
            )
        )
        return result

    expected_status = int(statuses[0])
    test = TestDefinition(
        test_id=f"{operation.operation_id}.happy",
        operation_id=operation.operation_id,
        rule="G1",
        request=baseline_to_request(baseline),
        expected_status=expected_status,
        blocked=baseline.blocked,
        blocked_reason=baseline.blocked_reason,
    )
    result.tests.append(test)
    return result
