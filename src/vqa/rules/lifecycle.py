"""G14 -- opt-in resource lifecycle checks.

One configured resource becomes one executable scenario: create a fresh
instance, read it back, delete it, then prove it is no longer readable.
The multi-call execution happens in ``execution.runner``; this module only
adds the deterministic plan recipe.
"""

from __future__ import annotations

from ..config import ResourcesConfig
from .model import RuleResult, TestDefinition


def generate(resources: ResourcesConfig) -> RuleResult:
    result = RuleResult()
    for resource_name, resource_def in resources.resources.items():
        if resource_def.lifecycle is None:
            continue
        result.tests.append(
            TestDefinition(
                test_id=f"{resource_name}.lifecycle",
                operation_id=resource_def.created_by[0],
                rule="G14",
                request={},
                expected_status=None,
                metadata={"kind": "lifecycle", "resource_name": resource_name},
            )
        )
    return result
