"""Assembles G1/G2/G3/G6/G7/G8/G9/G10/G12/G13 rule output into the flat,
ordered, ID'd plan.

Order (locked): operations in spec document order; within an operation,
happy -> boundaries (schema field order) -> missing-required (depth-first)
-> invalid-value -> idempotency -> doc-example replay (G10) -> malformed
body (G12) -> auth enforcement (G13). Cross-tenant isolation (G7, V2 M9) and
partial-failure/transactional integrity (G9, V2 M11) both run once per
RESOURCE/FIXTURE, not once per operation -- appended after the per-operation
loop, in resources.yaml's own declared order. Declared cases (M6) are
appended after all generated tests.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..baseline import build_baseline, load_qa_data
from ..rules import (
    auth_enforcement,
    boundaries,
    cross_tenant,
    doc_example_replay,
    happy_path,
    idempotency,
    invalid_value,
    malformed_body,
    partial_failure,
    required_missing,
    ui_pages,
)
from ..rules.model import SkipRecord
from .coverage import check_spec_coverage
from .declared_cases import build_declared_case_tests
from .model import Plan
from .ui_cases import build_ui_case_tests

if TYPE_CHECKING:
    from ..config import LoadedCases, QAProject


def _operation_ids_covered_by_a_declared_repeat_call(cases: "LoadedCases") -> set[str]:
    """G8 dedup: an operationId whose repeat-call behavior a declared case
    ALREADY hand-writes (a workflow whose last two steps call the same
    operation with the same static body) -- auto-generating G8 for it too
    would produce a near-duplicate row, not new coverage."""
    covered: set[str] = set()
    for _file, case in cases.iter_in_order():
        if case.workflow is None or len(case.workflow) < 2:
            continue
        last, second_last = case.workflow[-1], case.workflow[-2]
        if last.operation == second_last.operation and last.body == second_last.body:
            covered.add(last.operation)
    return covered


def build_plan(project: "QAProject", environment: str | None = None, enforce_coverage: bool = True) -> Plan:
    if environment is None:
        environment = next(iter(project.qa_config.environments.keys()))

    qa_data = load_qa_data(project.project_dir, environment)
    plan = Plan()
    seen_ids: set[str] = set()
    repeat_call_covered = _operation_ids_covered_by_a_declared_repeat_call(project.cases)

    for operation in project.contract.operations:
        baseline = build_baseline(operation, qa_data, project.resources)

        for rule_result in (
            happy_path.generate(operation, baseline),
            boundaries.generate(operation, baseline, project.qa_config.validation_error_status),
            required_missing.generate(operation, baseline, project.qa_config.validation_error_status),
            invalid_value.generate(operation, baseline, project.qa_config.validation_error_status),
        ):
            for test in rule_result.tests:
                if test.test_id in seen_ids:
                    raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
                seen_ids.add(test.test_id)
                plan.tests.append(test)
            plan.skips.extend(rule_result.skips)

        idempotency_result = idempotency.generate(
            operation, baseline, project.resources, project.qa_config.idempotency_conflict_status
        )
        if operation.operation_id in repeat_call_covered and idempotency_result.tests:
            plan.skips.append(
                SkipRecord(
                    rule="G8",
                    operation_id=operation.operation_id,
                    field=None,
                    reason="a declared case already covers this operation's repeat-call scenario -- not duplicated",
                )
            )
        else:
            for test in idempotency_result.tests:
                if test.test_id in seen_ids:
                    raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
                seen_ids.add(test.test_id)
                plan.tests.append(test)
        plan.skips.extend(idempotency_result.skips)

        doc_example_result = doc_example_replay.generate(operation)
        for test in doc_example_result.tests:
            if test.test_id in seen_ids:
                raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
            seen_ids.add(test.test_id)
            plan.tests.append(test)
        plan.skips.extend(doc_example_result.skips)

        malformed_result = malformed_body.generate(operation, baseline)
        for test in malformed_result.tests:
            if test.test_id in seen_ids:
                raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
            seen_ids.add(test.test_id)
            plan.tests.append(test)
        plan.skips.extend(malformed_result.skips)

        auth_result = auth_enforcement.generate(operation, baseline)
        for test in auth_result.tests:
            if test.test_id in seen_ids:
                raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
            seen_ids.add(test.test_id)
            plan.tests.append(test)
        plan.skips.extend(auth_result.skips)

    cross_tenant_result = cross_tenant.generate(project.resources)
    for test in cross_tenant_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)
    plan.skips.extend(cross_tenant_result.skips)

    partial_failure_result = partial_failure.generate(project.resources)
    for test in partial_failure_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)
    plan.skips.extend(partial_failure_result.skips)

    ui_page_result = ui_pages.generate(project.qa_config.ui)
    for test in ui_page_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)

    declared_result = build_declared_case_tests(project.cases, project.contract, qa_data, project.resources)
    for test in declared_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)
    plan.skips.extend(declared_result.skips)

    ui_case_result = build_ui_case_tests(project.ui_cases, project.qa_config.ui)
    for test in ui_case_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)

    if enforce_coverage:
        check_spec_coverage(plan, project.contract, project.qa_config.coverage_exceptions)

    return plan
