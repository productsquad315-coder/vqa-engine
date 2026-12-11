"""G3 -- Missing required: baseline minus one required field at a time.

Covers required fields in the body (including nested required fields inside
required objects, via dotted paths), plus required query parameters, plus
required headers. Path parameters are never targeted -- removing one changes
the route, not the request.

Candidates come straight from the baseline's own provenance: every field the
builder resolved as `required=True`, at any depth, in query/header/body.
This naturally covers "a required field inside a required object" too --
both the object's own path (e.g. "body.metadata") and its required child's
path (e.g. "body.metadata.note") independently appear as provenance entries
when a required nested object contributes its own required children.
"""

from __future__ import annotations

from ..baseline import Baseline
from ..baseline.validity import contradicts_contract
from ..contract import Operation
from .model import RuleResult, SkipRecord, TestDefinition, expectation_metadata
from .request_ops import assert_single_fault, baseline_to_request, remove_at


def generate(operation: Operation, baseline: Baseline, validation_error_status: int) -> RuleResult:
    result = RuleResult()

    if baseline.blocked:
        return result  # can't safely remove a field from a request that never resolved

    base_request = baseline_to_request(baseline)

    for field_path in baseline.field_paths():
        prov = baseline.provenance[field_path]
        if prov.location == "path":
            continue
        if not prov.required:
            continue
        if field_path.endswith("[]") or "[]" in field_path:
            continue  # synthetic array-item path, not a removable object key

        modified_request = remove_at(base_request, field_path)
        assert_single_fault(base_request, modified_request, field_path)
        if contradicts_contract(operation, modified_request, expect_valid=False):
            result.skips.append(
                SkipRecord(
                    rule="G3",
                    operation_id=operation.operation_id,
                    field=field_path,
                    reason="the contract still accepts the request without this field "
                    "(e.g. another oneOf/anyOf branch matches) -- rejection is not a trusted expectation",
                )
            )
            continue

        result.tests.append(
            TestDefinition(
                test_id=f"{operation.operation_id}.required.{field_path}",
                operation_id=operation.operation_id,
                rule="G3",
                request=modified_request,
                expected_status=validation_error_status,
                metadata={
                    "field": field_path,
                    **expectation_metadata(
                        "declared" if str(validation_error_status) in operation.responses else "inferred",
                        (
                            f"required field plus declared HTTP {validation_error_status} response"
                            if str(validation_error_status) in operation.responses
                            else f"project validation_error_status={validation_error_status}; status is not declared by this operation"
                        ),
                    ),
                },
            )
        )

    return result
