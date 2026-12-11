"""G7 -- Cross-tenant isolation: for every resource marked `tenant_scoped:
true` in resources.yaml, generate one test that creates it as tenant A and
attempts to read it as tenant B, expecting a response indistinguishable
from "doesn't exist."

Unlike G1-G6, this rule doesn't operate per-operation -- it operates
per-RESOURCE, directly over resources.yaml, since "is this resource
isolated" isn't a property of any single operation's schema. Called once
from plan/assembler.py, not once per operation.

Config validation (tenant_scoped requires `read`, every environment needs
`secondary_tenant_headers`) already happened in config/loader.py by the
time this runs -- a project that fails those checks never reaches
plan-building at all. The one thing NOT enforced at config-load time is
the resource-name/fixture-name convention this rule depends on to build a
fresh instance (resources.yaml's existing convention, e.g. `code` resource
+ `code` fixture) -- if there's no fixture with the resource's exact name,
this rule skips it and says so, rather than guessing which fixture to use.

Actually building the resource, reading it as each tenant, and comparing
the two responses all require live calls -- that happens in
execution/runner.py at RUN time, not here. This rule only produces the
plan-time "recipe": which resource, nothing else.
"""

from __future__ import annotations

from ..config import ResourcesConfig
from .model import RuleResult, SkipRecord, TestDefinition


def generate(resources: ResourcesConfig) -> RuleResult:
    result = RuleResult()

    for resource_name, resource_def in resources.resources.items():
        if not resource_def.tenant_scoped:
            continue

        if resource_name not in resources.fixtures:
            result.skips.append(
                SkipRecord(
                    rule="G7",
                    operation_id=resource_def.read.operation if resource_def.read else "?",
                    field=None,
                    reason=(
                        f"resource {resource_name!r} is tenant_scoped but no fixture named "
                        f"{resource_name!r} exists to build a fresh instance from"
                    ),
                )
            )
            continue

        result.tests.append(
            TestDefinition(
                test_id=f"{resource_name}.cross_tenant_isolation",
                operation_id=resource_def.read.operation,
                rule="G7",
                request={},
                expected_status=None,
                metadata={"kind": "cross_tenant", "resource_name": resource_name},
            )
        )

    return result
