"""G20 -- opt-in, stateless HTTP-method enforcement checks."""

from ..config import MethodEnforcementDef
from ._ids import IdAllocator
from .model import RuleResult, TestDefinition, expectation_metadata


def generate(definitions: list[MethodEnforcementDef]) -> RuleResult:
    ids = IdAllocator()
    return RuleResult(tests=[
        TestDefinition(
            test_id=ids.unique(f"{definition.operation}.method_enforcement.{definition.method.lower()}"),
            operation_id=definition.operation,
            rule="G20",
            request={},
            expected_status=definition.expected_status,
            metadata={
                "kind": "method_enforcement",
                "method_enforcement": definition.model_dump(),
                **expectation_metadata("authored", "method-enforcement expectation configured by the project"),
            },
        )
        for definition in definitions
    ])
