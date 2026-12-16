"""Assembles G1-G19 rule output (for the implemented rule IDs) into the flat,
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

from dataclasses import replace
from typing import TYPE_CHECKING, Optional

from ..baseline import build_baseline, load_qa_data
from ..baseline.validity import validate_positive_request
from ..rules import (
    auth_enforcement,
    async_jobs,
    boundaries,
    cross_tenant,
    collection_invariants,
    doc_example_replay,
    happy_path,
    idempotency,
    invalid_value,
    lifecycle,
    pagination,
    malformed_body,
    method_enforcement,
    openapi_links,
    partial_failure,
    required_missing,
    rate_limits,
    transitions,
)
from ..contract.model import operation_conversion_block_reason
from ..rules.model import SkipRecord, TestDefinition, expectation_metadata
from ..rules.request_ops import baseline_to_request
from .coverage import check_required_coverage_guidance, check_spec_coverage
from .declared_cases import build_declared_case_tests
from .model import Plan

if TYPE_CHECKING:
    from ..config import LoadedCases, QAProject


PROFILES = ("observe", "strict")

_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_RESOURCE_MANAGED_MUTATION_KINDS = {
    "cross_tenant", "idempotency", "partial_failure", "lifecycle", "transition", "async_job",
}


def _contains_fixture(value) -> bool:
    if isinstance(value, dict):
        return any(_contains_fixture(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_fixture(item) for item in value)
    return isinstance(value, str) and value.startswith("<fixture:") and value.endswith(">")


def _block_conversion_losses(plan: Plan, project: "QAProject") -> None:
    """Never run an operation whose Swagger 2 conversion lost required semantics.

    A request built from a contract that silently dropped, say, a required
    parameter's serialization would fail for reasons that look like API defects.
    """
    operations = project.contract.by_operation_id
    guarded: list[TestDefinition] = []
    for test in plan.tests:
        operation = operations.get(test.operation_id)
        reason = operation_conversion_block_reason(operation) if operation is not None else None
        if reason:
            # Lead with the conversion loss even when the test was already
            # blocked for a downstream symptom such as a missing path value.
            blocked_reason = reason if not test.blocked else f"{reason}; {test.blocked_reason}"
            test = replace(
                test, blocked=True, blocked_reason=blocked_reason,
                metadata={**test.metadata, "conversion_block": reason},
            )
        guarded.append(test)
    plan.tests = guarded


def _enforce_cost_policy(plan: Plan, project: "QAProject") -> None:
    """Operations flagged `cost_sensitive_operations` in qa.yaml are blocked
    unconditionally, before every other gate in this module -- read-only
    mode, a configured resource, and even a human-reviewed declared case
    (`_enforce_mutation_safety`'s "authored case" allowance) all defer to
    this, because every later gate skips a test that already arrives
    blocked. Spending real money/credits is a different constraint than
    write-safety, and the engine must never guess at it, so this is purely
    a QA-authored opt-in: no operation is ever blocked here without a named
    reason in qa.yaml."""
    reasons = {op.operation_id: op.reason for op in project.qa_config.cost_sensitive_operations}
    if not reasons:
        return
    guarded: list[TestDefinition] = []
    for test in plan.tests:
        reason = reasons.get(test.operation_id)
        if reason is None:
            guarded.append(test)
            continue
        policy = f"operation flagged cost-sensitive: {reason} (see qa.yaml cost_sensitive_operations)"
        guarded.append(replace(
            test, blocked=True, blocked_reason=policy,
            metadata={**test.metadata, "mutation_policy": policy, "blocked_category": "policy_excluded"},
        ))
    plan.tests = guarded


_QUICK_FIX_MARKERS = ("needs a bound fixture",)
_POLICY_EXCLUDED_MARKERS = (
    "read-only run blocks",
    "operation flagged cost-sensitive",
    "strict profile:",
)
_NEEDS_DECISION_MARKERS = ("ownership and cleanup policy",)


def _categorize_blocked(plan: Plan) -> None:
    """Tags every Blocked test with `metadata["blocked_category"]`, one of
    "quick_fix" (a GET missing a literal path/query value -- safe, no
    cleanup implications), "needs_decision" (a write with no reviewed
    ownership/cleanup policy -- a real design choice), or "policy_excluded"
    (read-only mode, strict profile, or a cost-sensitive exclusion -- working
    as intended). An unrecognized reason defaults to "needs_decision", the
    safer of the three: never silently call something a trivial fix."""
    categorized: list[TestDefinition] = []
    for test in plan.tests:
        if not test.blocked or test.metadata.get("blocked_category"):
            categorized.append(test)
            continue
        reason = test.blocked_reason or ""
        if any(marker in reason for marker in _QUICK_FIX_MARKERS):
            category = "quick_fix"
        elif any(marker in reason for marker in _POLICY_EXCLUDED_MARKERS):
            category = "policy_excluded"
        elif any(marker in reason for marker in _NEEDS_DECISION_MARKERS):
            category = "needs_decision"
        else:
            category = "needs_decision"
        categorized.append(replace(test, metadata={**test.metadata, "blocked_category": category}))
    plan.tests = categorized


def _enforce_mutation_safety(plan: Plan, project: "QAProject", *, read_only: bool) -> None:
    """Apply one write gate after every rule has generated its tests.

    Safety cannot live in G1 alone: an invalid-value or missing-field probe
    can unexpectedly succeed and mutate the target too. Every generated or
    authored write reaches this final gate, including future rules.
    """
    operations = project.contract.by_operation_id
    create_ops = {
        operation
        for resource in project.resources.resources.values()
        for operation in resource.created_by
    }
    cleanup_ops = {
        resource.cleanup.operation for resource in project.resources.resources.values()
    }
    guarded: list[TestDefinition] = []
    for test in plan.tests:
        operation = operations.get(test.operation_id)
        kind = test.metadata.get("kind")
        # G20 sends the probe method under test, not the operation's own
        # declared method, so that is the method the gate must judge.
        mutating_probe = False
        sent_method = operation.method if operation is not None else None
        if kind == "method_enforcement":
            sent_method = ((test.metadata.get("method_enforcement") or {}).get("method") or "").upper()
            mutating_probe = sent_method in _MUTATING_METHODS
        if operation is None or sent_method not in _MUTATING_METHODS or test.blocked:
            guarded.append(test)
            continue
        metadata = dict(test.metadata)
        if read_only:
            allowed = False
            policy = "read-only run blocks every POST, PUT, PATCH, and DELETE request"
        elif mutating_probe:
            allowed = True
            policy = f"reviewed {sent_method} method-enforcement probe; the engine manages no cleanup for it"
        elif kind in {"workflow", "openapi_link"} and metadata.get("cleanup"):
            allowed = True
            policy = f"{kind} declares reviewed cleanup"
        elif kind in _RESOURCE_MANAGED_MUTATION_KINDS and project.resources.resources:
            allowed = True
            policy = f"{kind} is generated from a configured resource and uses its cleanup ledger"
        elif operation.operation_id in create_ops:
            allowed = True
            policy = "operation creates a configured GOVI-owned resource with cleanup"
        elif operation.operation_id in cleanup_ops and _contains_fixture(test.request):
            allowed = True
            policy = "operation cleans a configured fixture-owned resource"
        elif _contains_fixture(test.request) and project.resources.resources:
            allowed = True
            policy = "operation mutates a configured fixture-owned resource"
        elif test.rule == "declared_case" and kind == "single" and not metadata.get("expanded"):
            # The author named this one operation, body and expected status.
            # An `operations:` case fans out over many operations nobody
            # reviewed individually, so it never gets this allowance.
            allowed = True
            policy = "authored case names this operation explicitly; the engine manages no cleanup for it"
        else:
            allowed = False
            policy = (
                f"{operation.method} request has no reviewed Govi Testing Engine ownership and cleanup policy; "
                "configure resources.yaml or use a reviewed workflow with cleanup"
            )
        # A rule that already named its specific policy (G1 names the owned
        # resource and its cleanup operation) keeps it when the gate agrees;
        # the gate's wording is the fallback and always wins on a block.
        if not allowed or not metadata.get("mutation_policy"):
            metadata["mutation_policy"] = policy
        guarded.append(replace(
            test,
            blocked=not allowed,
            blocked_reason=None if allowed else policy,
            metadata=metadata,
        ))
    plan.tests = guarded


_SECONDARY_RESOURCE_METHODS = {"POST", "PUT", "PATCH"}
# Kinds/rules excluded below already have a human or the engine's own
# cleanup ledger accounting for everything that call does -- an authored
# single-case the human explicitly named (test.rule == "declared_case"), a
# method-enforcement probe, or a _RESOURCE_MANAGED_MUTATION_KINDS test (G16
# async-job-start, G7/G9/G14/G19's own fixture-cleanup-ledger kinds) and
# workflow/openapi_link tests (their own declared `cleanup`, checked by
# _enforce_mutation_safety already). Re-auditing those here would flag a
# field a reviewer already signed off on, not a gap nobody looked at. Only
# the plan's own three AUTOMATIC ownership/fixture allowances -- a create_op,
# a fixture-owned mutation, or a fixture-owned cleanup -- are this check's
# actual audience, the same three computed the same way as in
# _enforce_mutation_safety just above (not matched by policy text, which G1
# itself overwrites with resource-specific wording).
_SECONDARY_RESOURCE_EXCLUDED_KINDS = _RESOURCE_MANAGED_MUTATION_KINDS | {
    "workflow", "openapi_link", "method_enforcement",
}


def _enforce_secondary_resource_policy(plan: Plan, project: "QAProject") -> None:
    """Catches a write the prior gate already allowed (because it consumes an
    owned, bound path parameter -- e.g. a widget_id) whose own success
    response plausibly creates a SECOND, different id-shaped resource that
    nothing in resources.yaml owns or knows how to clean up.

    This is a real gap, not a hypothetical: an operation like a "start an
    export job" call on an owned widget can return a brand-new job_id that
    the ownership gate above never looks at, because that gate only checks
    the request's path parameters, not the response body. Without this
    check, such a write fires for real under --approve-writes with zero
    review of the second resource's irreversibility.

    Conservative by design, matching "no randomness anywhere": stays silent
    whenever there is nothing concrete to flag (no declared JSON success
    schema, no id-shaped property, or the only id-shaped property is the
    same field already reviewed as this operation's own owned resource, is
    just this request's own path parameter echoed back, or is itself one of
    the request's own declared inputs -- a field the client supplied (body,
    query, or header) and the response merely echoes is a REFERENCE to
    something that already exists (a parent/foreign id), not a newly
    created resource; confirmed against a real fixture, where createWidget's
    response echoes the client-supplied `app_id` it was given, which is not
    a second resource this call created)."""
    from .async_job_proposals import _ID_NAME_RE, _json_object_properties

    operations = project.contract.by_operation_id
    create_ops = {
        operation_id
        for resource in project.resources.resources.values()
        for operation_id in resource.created_by
    }
    cleanup_ops = {
        resource.cleanup.operation for resource in project.resources.resources.values()
    }
    owned_id_field: dict[str, str] = {}
    for resource in project.resources.resources.values():
        bare_field = resource.id[2:] if resource.id.startswith("$.") else resource.id
        for op_id in resource.created_by:
            owned_id_field[op_id] = bare_field

    guarded: list[TestDefinition] = []
    for test in plan.tests:
        operation = operations.get(test.operation_id)
        kind = test.metadata.get("kind")
        if (
            test.blocked
            or operation is None
            or operation.method not in _SECONDARY_RESOURCE_METHODS
            or test.rule == "declared_case"
            or kind in _SECONDARY_RESOURCE_EXCLUDED_KINDS
        ):
            guarded.append(test)
            continue

        automatic_ownership = (
            operation.operation_id in create_ops
            or (operation.operation_id in cleanup_ops and _contains_fixture(test.request))
            or (_contains_fixture(test.request) and project.resources.resources)
        )
        if not automatic_ownership:
            guarded.append(test)
            continue

        already_owned = owned_id_field.get(operation.operation_id)
        own_input_names = {p.name for p in operation.parameters} | set(
            _json_object_properties(operation.request_body_schema)
        )
        # A field can also be already-accounted-for because it belongs to a
        # resource this operation merely CONSUMES (via a bound path parameter),
        # not one it creates. E.g. patchWidget's response echoes `app_id` --
        # a field that was never patchWidget's own input, but WAS createWidget's
        # own input when this exact widget was made. Without tracing back to
        # the resource's creator operation(s), that echoed field looks like an
        # unaccounted-for second resource and isn't one -- a false positive
        # confirmed against this exact fixture (fake_widget_api's Widget
        # response: widget_id, app_id, status).
        for parameter in operation.parameters:
            if parameter.location != "path":
                continue
            resource_name = project.resources.resolve_binding(
                operation.operation_id, f"path.{parameter.name}"
            )
            resource = project.resources.resources.get(resource_name) if resource_name else None
            if resource is None:
                continue
            bare_id = resource.id[2:] if resource.id.startswith("$.") else resource.id
            own_input_names.add(bare_id)
            for creator_op_id in resource.created_by:
                creator_op = operations.get(creator_op_id)
                if creator_op is None:
                    continue
                own_input_names |= {p.name for p in creator_op.parameters} | set(
                    _json_object_properties(creator_op.request_body_schema)
                )

        unaccounted_field: Optional[str] = None
        for status in operation.success_statuses:
            response = operation.responses.get(status)
            if response is None or response.content_type != "application/json":
                continue
            for field_name in _json_object_properties(response.schema):
                if not _ID_NAME_RE.search(field_name):
                    continue
                if field_name == already_owned:
                    continue  # this operation's own reviewed, owned resource
                if field_name in own_input_names:
                    continue  # a client-supplied reference, echoed back -- not newly created
                unaccounted_field = field_name
                break
            if unaccounted_field:
                break

        if unaccounted_field is None:
            guarded.append(test)
            continue

        policy = (
            f"response field '{unaccounted_field}' looks like a second created resource with no "
            "reviewed ownership and cleanup policy; map it in resources.yaml or author a reviewed case"
        )
        guarded.append(replace(
            test, blocked=True, blocked_reason=policy,
            metadata={**test.metadata, "mutation_policy": policy, "blocked_category": "needs_decision"},
        ))
    plan.tests = guarded


_NEGATIVE_RULES = {"G2", "G3", "G6", "G12", "G13"}


def _mark_baseline_trust(plan: Plan, verdicts: dict[str, Optional[str]]) -> None:
    """Negative tests built from an unverified positive baseline cannot prove
    the API wrong: the request may be rejected for a reason unrelated to the
    mutation under test. Their expectation drops to "unresolved" so they can
    never be reported as API behavior. Verified baselines add nothing to the
    metadata, which keeps plans for healthy projects byte-stable."""
    marked: list[TestDefinition] = []
    for test in plan.tests:
        reason = verdicts.get(test.operation_id)
        if (
            test.rule not in _NEGATIVE_RULES
            or test.blocked
            or reason is None
            or "expectation_confidence" not in test.metadata
        ):
            marked.append(test)
            continue
        source = test.metadata.get("expectation_source")
        marked.append(replace(test, metadata={
            **test.metadata,
            **expectation_metadata(
                "unresolved",
                f"{source}; downgraded because the positive baseline is unverified: {reason}" if source
                else f"positive baseline is unverified: {reason}",
            ),
            "baseline_verified": False,
            "baseline_unverified_reason": reason,
        }))
    plan.tests = marked


def _enforce_profile(plan: Plan, profile: str) -> None:
    """strict: only checks whose expected outcome is declared or authored run."""
    plan.profile = profile
    if profile != "strict":
        return
    guarded: list[TestDefinition] = []
    for test in plan.tests:
        confidence = test.metadata.get("expectation_confidence")
        if test.blocked or confidence not in ("inferred", "unresolved"):
            guarded.append(test)
            continue
        expected = f"expected {test.expected_status} " if test.expected_status is not None else "expectation "
        field_name = test.metadata.get("field")
        policy = (
            f"strict profile: {expected}is {confidence} ({test.metadata.get('expectation_source')}), "
            f"not declared in the contract [rule {test.rule}"
            + (f", field {field_name}" if field_name else "")
            + "]"
        )
        guarded.append(replace(
            test, blocked=True, blocked_reason=policy, metadata={**test.metadata, "profile_policy": policy},
        ))
    plan.tests = guarded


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


def build_plan(
    project: "QAProject", environment: str | None = None,
    enforce_coverage: bool = True, read_only: bool = False, profile: str = "observe",
) -> Plan:
    if profile not in PROFILES:
        raise ValueError(f"unknown run profile {profile!r}; choose one of: {', '.join(PROFILES)}")
    if environment is None:
        environment = next(iter(project.qa_config.environments.keys()))
    if environment not in project.qa_config.environments:
        from ..config.errors import ConfigError, ConfigValidationError

        declared = ", ".join(sorted(project.qa_config.environments)) or "none"
        raise ConfigValidationError(
            [ConfigError("qa.yaml", "environments", f"unknown environment {environment!r}; declared: {declared}")]
        )

    qa_data = load_qa_data(project.project_dir, environment)
    plan = Plan()
    seen_ids: set[str] = set()
    repeat_call_covered = _operation_ids_covered_by_a_declared_repeat_call(project.cases)

    baseline_problems: dict[str, str] = {}
    for operation in project.contract.operations:
        baseline = build_baseline(operation, qa_data, project.resources)
        problem = baseline.blocked_reason or "; ".join(
            validate_positive_request(operation, baseline_to_request(baseline))
        )
        if problem:
            baseline_problems[operation.operation_id] = problem

        for rule_result in (
            happy_path.generate(operation, baseline, project.resources),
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
            operation, baseline, project.resources, project.qa_config.idempotency_conflict_status,
            project.qa_config.idempotency_exceptions,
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

    lifecycle_result = lifecycle.generate(project.resources)
    for test in lifecycle_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)
    plan.skips.extend(lifecycle_result.skips)

    pagination_result = pagination.generate(project.qa_config.pagination)
    for test in pagination_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)
    plan.skips.extend(pagination_result.skips)

    async_job_result = async_jobs.generate(project.qa_config.async_jobs)
    for test in async_job_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)

    rate_limit_result = rate_limits.generate(project.qa_config.rate_limits)
    for test in rate_limit_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)

    method_enforcement_result = method_enforcement.generate(project.qa_config.method_enforcement)
    for test in method_enforcement_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)

    openapi_link_result = openapi_links.generate(project.contract, project.resources)
    for test in openapi_link_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)
    plan.skips.extend(openapi_link_result.skips)

    collection_result = collection_invariants.generate(project.qa_config.collection_invariants)
    for test in collection_result.tests:
        if test.test_id in seen_ids:
            raise ValueError(f"Duplicate test ID produced by plan assembly: {test.test_id!r}")
        seen_ids.add(test.test_id)
        plan.tests.append(test)

    transition_result = transitions.generate(project.resources)
    for test in transition_result.tests:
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

    _enforce_cost_policy(plan, project)
    _block_conversion_losses(plan, project)
    _enforce_mutation_safety(plan, project, read_only=read_only)
    _enforce_secondary_resource_policy(plan, project)

    # A happy path the mutation gate blocks proves nothing about its baseline.
    # (--read-only is a run choice, not a baseline defect, so it is excluded.)
    if not read_only:
        for test in plan.tests:
            if test.rule == "G1" and test.blocked and test.operation_id not in baseline_problems:
                baseline_problems[test.operation_id] = test.blocked_reason or "happy-path test is blocked"
    _mark_baseline_trust(plan, baseline_problems)
    _enforce_profile(plan, profile)
    _categorize_blocked(plan)

    if enforce_coverage:
        check_spec_coverage(plan, project.contract, project.qa_config.coverage_exceptions)
        check_required_coverage_guidance(project, plan)

    return plan
