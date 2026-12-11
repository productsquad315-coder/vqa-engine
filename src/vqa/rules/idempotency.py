"""G8 -- Idempotency / repeat-action: call a mutating operation, then call
the EXACT SAME resolved request again. Generalizes what declared cases
already hand-write per-resource ("activate an already active code" and
similar) into something automatic for every mutating operation.

Only generated for POST/PATCH/PUT/DELETE operations with a single declared
2xx (the same happy-status precondition G1 already requires). The expected
conflict status is NEVER guessed: it comes from `resources.yaml`'s
per-resource `idempotency_conflict_status` override (only applies to an
operation that's that resource's `created_by`) or qa.yaml's top-level
default; an operation with neither configured is skipped, recorded, not
silently assumed.

Actually sending the request twice and comparing needs live calls -- that
happens in execution/runner.py's `_run_idempotency_case`. This rule only
produces the plan-time recipe: the resolved baseline request (same shape
G1 uses, including any `<fixture:...>` placeholder the execution layer
resolves once, then reuses for BOTH calls) plus the expected statuses for
each.
"""

from __future__ import annotations

from typing import Optional, Sequence

from ..baseline import Baseline
from ..config import ResourcesConfig
from ..contract import Operation
from .model import RuleResult, SkipRecord, TestDefinition, expectation_metadata
from .request_ops import baseline_to_request

_MUTATING_METHODS = ("POST", "PATCH", "PUT", "DELETE")


def resolve_conflict_status(operation: Operation, resources: ResourcesConfig, top_level_default: Optional[int]) -> Optional[int]:
    for resource_def in resources.resources.values():
        if operation.operation_id in resource_def.created_by and resource_def.idempotency_conflict_status is not None:
            return resource_def.idempotency_conflict_status
    return top_level_default


def generate(
    operation: Operation,
    baseline: Baseline,
    resources: ResourcesConfig,
    top_level_conflict_status: Optional[int],
    idempotency_exceptions: Sequence[str] = (),
) -> RuleResult:
    result = RuleResult()

    if operation.method.upper() not in _MUTATING_METHODS:
        return result

    if operation.operation_id in idempotency_exceptions:
        result.skips.append(
            SkipRecord(
                rule="G8",
                operation_id=operation.operation_id,
                field=None,
                reason="operation is listed under qa.yaml's `idempotency_exceptions` -- "
                "repeat calls are a declared, reviewed non-issue for this operation, so no "
                "G8 test is generated",
            )
        )
        return result

    happy_statuses = operation.success_statuses
    if len(happy_statuses) != 1:
        result.skips.append(
            SkipRecord(
                rule="G8",
                operation_id=operation.operation_id,
                field=None,
                reason="operation has no single declared 2xx to expect -- needs a QA pick, out of scope for auto-generation",
            )
        )
        return result
    happy_status = int(happy_statuses[0])

    conflict_status = resolve_conflict_status(operation, resources, top_level_conflict_status)
    if conflict_status is None:
        result.skips.append(
            SkipRecord(
                rule="G8",
                operation_id=operation.operation_id,
                field=None,
                reason="no idempotency_conflict_status configured (qa.yaml top-level or per-resource) -- never guessed",
            )
        )
        return result

    test = TestDefinition(
        test_id=f"{operation.operation_id}.repeat_call",
        operation_id=operation.operation_id,
        rule="G8",
        request=baseline_to_request(baseline),
        expected_status=conflict_status,
        blocked=baseline.blocked,
        blocked_reason=baseline.blocked_reason,
        metadata={
            "kind": "idempotency",
            "first_call_expected_status": happy_status,
            **expectation_metadata("authored", "idempotency conflict status configured by the project"),
        },
    )
    result.tests.append(test)
    return result
