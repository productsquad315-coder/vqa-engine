"""G1 -- Happy path: one test per operation, baseline unchanged."""

from __future__ import annotations

from ..baseline import Baseline
from ..baseline.model import FieldSource
from ..config import ResourcesConfig
from ..contract import Operation
from .model import RuleResult, SkipRecord, TestDefinition, expectation_metadata
from .request_ops import baseline_to_request
from ..baseline.validity import validate_positive_request


_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _mutation_policy(operation: Operation, baseline: Baseline, resources: ResourcesConfig) -> tuple[bool, str]:
    if operation.method not in _MUTATING_METHODS:
        return True, "read-only operation"
    for name, resource in resources.resources.items():
        if operation.operation_id in resource.created_by:
            return True, f"creates GOVI-owned resource {name!r}; cleanup uses {resource.cleanup.operation}"
        if operation.operation_id == resource.cleanup.operation:
            return True, f"reviewed cleanup operation for GOVI-owned resource {name!r}"
    fixtures = {
        str(field.value)[len("<fixture:"):-1]
        for field in baseline.provenance.values()
        if field.source == FieldSource.FIXTURE
        and isinstance(field.value, str)
        and field.value.startswith("<fixture:")
        and field.value.endswith(">")
    }
    owned = sorted(name for name in fixtures if name in resources.resources)
    if owned and len(owned) == len(fixtures):
        return True, "mutates fixture-owned resource(s): " + ", ".join(owned)
    return False, (
        f"generated {operation.method} write has no reviewed Govi Testing Engine resource ownership and cleanup policy; "
        "map it in resources.yaml or author a reviewed case"
    )


def generate(operation: Operation, baseline: Baseline, resources: ResourcesConfig | None = None) -> RuleResult:
    result = RuleResult()
    resources = resources or ResourcesConfig()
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
    request = baseline_to_request(baseline)
    invalid = [] if baseline.blocked else validate_positive_request(operation, request)
    mutation_ready, mutation_policy = _mutation_policy(operation, baseline, resources)
    provenance = {
        path: {"source": field.source.value, "origin": field.origin}
        for path, field in baseline.provenance.items()
    }
    test = TestDefinition(
        test_id=f"{operation.operation_id}.happy",
        operation_id=operation.operation_id,
        rule="G1",
        request=request,
        expected_status=expected_status,
        blocked=baseline.blocked or bool(invalid) or not mutation_ready,
        blocked_reason=(baseline.blocked_reason
                        or ("generated request is invalid: " + "; ".join(invalid) if invalid else None)
                        or (mutation_policy if not mutation_ready else None)),
        metadata={
            "input_sources": provenance,
            **expectation_metadata("declared", "single declared success response"),
            "mutation_policy": mutation_policy,
            **({"synthesized_upload": True} if baseline.synthesized_upload else {}),
        },
    )
    result.tests.append(test)
    return result
