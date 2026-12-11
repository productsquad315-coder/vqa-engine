"""G9 -- Partial-failure / transactional integrity: for every fixture with
a `transactional_integrity` entry in resources.yaml, generate one test that
runs the fixture's steps up to a configured point, deliberately forces the
NEXT step to fail (an override the request is expected to reject), then
retries that same step normally and checks the fixture doesn't leave a
stuck/orphaned resource behind.

This is the rule that would have caught an orphaned-record bug mechanically
instead of needing a human's judgment to notice it -- see the module
docstring in execution/runner.py's `_run_partial_failure_case` for how the
actual multi-call sequence and recovery check work; this rule only
produces the plan-time recipe (which fixture, which step).

Like G7 (cross-tenant isolation), this doesn't operate per-operation -- it
operates per-FIXTURE, directly over resources.yaml. Called once from
plan/assembler.py, not once per operation.
"""

from __future__ import annotations

from ..config import ResourcesConfig
from .model import RuleResult, TestDefinition


def generate(resources: ResourcesConfig) -> RuleResult:
    result = RuleResult()

    for fixture_name, injection in resources.transactional_integrity.items():
        steps = resources.fixtures[fixture_name]  # guaranteed present by config/loader.py's cross-validation
        failing_step = steps[injection.after_step + 1]

        result.tests.append(
            TestDefinition(
                test_id=f"{fixture_name}.partial_failure_after_step_{injection.after_step}",
                operation_id=failing_step.operation,
                rule="G9",
                request={},
                expected_status=None,
                metadata={"kind": "partial_failure", "fixture_name": fixture_name},
            )
        )

    return result
