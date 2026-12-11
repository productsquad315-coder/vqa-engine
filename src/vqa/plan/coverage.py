"""The Coverage Gate.

Direct answer to pilot feedback: the engine never generated a single test
for `POST /admin/tenants` in one early pass, and that gap was silent -- the
report just had no rows for it. G1 already attempts a test for every
operation with exactly one declared 2xx status, so a real gap now only
shows up for an operation G1 declines (no 2xx response, or more than one)
that no declared case picks up either. Either way, it must fail the build
loudly, not produce a report with a hole in it.

Deliberately NOT numbered into the G1-G5(+) per-test rule series: like G0's
smoke gate, this is a pre-flight check over the whole plan, not a check
that runs against one test's response. An earlier pass called this "G4",
colliding with the already-locked G4 (contract check,
validation/contract_check.py) -- renamed here, V2 build doc M8.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping

from ..atomic_io import write_text_atomic
from ..contract import ContractModel
from .model import Plan

if TYPE_CHECKING:
    from ..config import QAProject


@dataclass(frozen=True)
class CoverageGap:
    operation_id: str
    reason: str


@dataclass(frozen=True)
class CoverageGuidance:
    """One non-blocking, evidence-backed suggestion for stronger coverage."""

    operation_id: str
    category: str
    reason: str
    suggested_config: str

    def to_json_dict(self) -> dict[str, str]:
        return {
            "operation_id": self.operation_id,
            "category": self.category,
            "reason": self.reason,
            "suggested_config": self.suggested_config,
        }


@dataclass(frozen=True)
class OperationCoverage:
    """Executable and blocked coverage for one contract operation.

    Counts are kept separate so a generated-but-blocked check cannot make an
    operation look tested. The category counts describe executable checks
    only; blocked rules are retained explicitly for remediation.
    """

    operation_id: str
    executable: int
    blocked: int
    auth: int
    negative: int
    journeys: int
    excluded: bool
    executable_rules: tuple[str, ...]
    blocked_rules: tuple[str, ...]
    # Real execution evidence, grouped by result status (e.g. {"Pass": 3,
    # "Fail": 1}), when `build_operation_coverage` was given `results` rows
    # from a completed run's results.json. Empty (never None) when no
    # execution evidence was supplied -- this is the field
    # coverage_confidence._completed_count() reads via its "status_counts"
    # key to make the "covered" state reachable from real pipeline data.
    status_counts: Mapping[str, int] = field(default_factory=dict)
    # The specific blocked_reason(s) already recorded on the plan's blocked
    # TestDefinition rows (see rules/model.py), surfaced here instead of
    # being dropped. coverage_confidence.classify_operation() reads this via
    # its "blocked_reason" key to give a specific blocked message instead of
    # a generic fallback.
    blocked_reason: str = ""

    def to_json_dict(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "executable": self.executable,
            "blocked": self.blocked,
            "auth": self.auth,
            "negative": self.negative,
            "journeys": self.journeys,
            "excluded": self.excluded,
            "executable_rules": list(self.executable_rules),
            "blocked_rules": list(self.blocked_rules),
            "status_counts": dict(self.status_counts),
            "blocked_reason": self.blocked_reason,
        }


_AUTH_RULES = {"G7", "G13"}
_NEGATIVE_RULES = {"G2", "G3", "G6", "G12"}
_JOURNEY_RULES = {"G14", "G19", "G21"}


def _status_counts_by_operation(
    results: Iterable[Mapping[str, Any]] | None,
) -> dict[str, dict[str, int]]:
    """Group real execution-result rows into per-operation status counts.

    Advisory only: a row missing a usable operation_id/status is skipped
    rather than raising, so a malformed results.json can never break the
    (separate, pre-existing) coverage gate -- it only makes this one
    operation's evidence look thinner than it is.
    """
    counts: dict[str, dict[str, int]] = {}
    if results is None:
        return counts
    for row in results:
        if not isinstance(row, Mapping):
            continue
        operation_id = row.get("operation_id")
        status = row.get("status")
        if not isinstance(operation_id, str) or not operation_id:
            continue
        if not isinstance(status, str) or not status:
            continue
        bucket = counts.setdefault(operation_id, {})
        bucket[status] = bucket.get(status, 0) + 1
    return counts


def build_operation_coverage(
    plan: Plan, contract: ContractModel, exceptions: list[str] | None = None,
    results: Iterable[Mapping[str, Any]] | None = None,
) -> list[OperationCoverage]:
    """Return deterministic, operation-level coverage without inflating it.

    A declared multi-step case is a journey when its compiled metadata has a
    step list. This keeps authored business workflows visible alongside the
    generated G14/G19/G21 journeys.

    `results` is optional and accepts the already-parsed rows of a run's
    results.json (e.g. from `reporting.results_stream.iter_results_rows`).
    Omit it (the default) for a plan-only/onboarding-time call, where no
    execution evidence exists yet -- behavior is unchanged from before this
    parameter existed. When given, each operation's Pass/Fail result counts
    are surfaced through `OperationCoverage.status_counts`, which is what
    lets `coverage_confidence.classify_operation()` reach its "covered"
    state from real pipeline data instead of only from hand-built test rows.
    """
    rows: list[OperationCoverage] = []
    exception_ids = set(exceptions or [])
    status_counts = _status_counts_by_operation(results)
    # One pass over the plan instead of one scan per operation (5,000
    # operations x tens of thousands of tests was quadratic).
    tests_by_operation: dict[str, list] = {}
    for test in plan.tests:
        tests_by_operation.setdefault(test.operation_id, []).append(test)
    for operation in contract.operations:
        tests = tests_by_operation.get(operation.operation_id, [])
        executable = [test for test in tests if not test.blocked]
        blocked = [test for test in tests if test.blocked]
        declared_auth = {name.lower() for name in operation.auth_headers}

        def is_auth(test) -> bool:
            removed = {str(name).lower() for name in test.metadata.get("remove_headers", [])}
            # An authored remove-header case is itself explicit evidence that
            # the user intends an auth/required-header enforcement check,
            # even when an older contract omitted its security declaration.
            return test.rule in _AUTH_RULES or bool(removed & declared_auth) or bool(removed)

        def is_negative(test) -> bool:
            expected = test.metadata.get("expect", {}).get("status")
            return test.rule in _NEGATIVE_RULES or (
                test.rule == "declared_case" and isinstance(expected, int) and expected >= 400
            )

        def is_journey(test) -> bool:
            return test.rule in _JOURNEY_RULES or (
                test.rule == "declared_case" and bool(test.metadata.get("workflow_steps"))
            )

        blocked_reasons = sorted({
            test.blocked_reason for test in blocked
            if isinstance(test.blocked_reason, str) and test.blocked_reason.strip()
        })

        rows.append(OperationCoverage(
            operation_id=operation.operation_id,
            executable=len(executable),
            blocked=len(blocked),
            auth=sum(is_auth(test) for test in executable),
            negative=sum(is_negative(test) for test in executable),
            journeys=sum(is_journey(test) for test in executable),
            excluded=operation.operation_id in exception_ids,
            executable_rules=tuple(sorted({test.rule for test in executable})),
            blocked_rules=tuple(sorted({test.rule for test in blocked})),
            status_counts=status_counts.get(operation.operation_id, {}),
            blocked_reason="; ".join(blocked_reasons),
        ))
    return rows


def write_operation_coverage(rows: list[OperationCoverage], path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"operations": [row.to_json_dict() for row in rows]}
    # Atomic: a crash must never leave a half-written coverage.json.
    write_text_atomic(path, json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True) + "\n")


class CoverageGapError(Exception):
    def __init__(self, gaps: list[CoverageGap]) -> None:
        self.gaps = gaps
        lines = [
            f"{len(gaps)} operation(s) have zero test coverage -- add a declared case, "
            f"or list them under qa.yaml's `coverage_exceptions` if this is intentional:"
        ]
        for gap in gaps:
            lines.append(f"  - {gap.operation_id}: {gap.reason}")
        super().__init__("\n".join(lines))


class RequiredCoverageGuidanceError(CoverageGapError):
    """An explicitly promoted guidance category still has real evidence."""

    def __init__(self, guidance: list[CoverageGuidance]) -> None:
        self.guidance = guidance
        lines = [
            f"{len(guidance)} required coverage-guidance item(s) remain -- fix the coverage "
            "or remove that category from qa.yaml's `coverage_guidance_required`:"
        ]
        for item in guidance:
            lines.append(f"  - {item.operation_id} [{item.category}]: {item.reason}")
        # Keep this a CoverageGapError subclass so the existing CLI/run
        # preflight handler reports it cleanly, without invoking that class's
        # incompatible list-of-CoverageGap constructor.
        Exception.__init__(self, "\n".join(lines))


def find_coverage_gaps(
    plan: Plan, contract: ContractModel, exceptions: list[str] | None = None
) -> list[CoverageGap]:
    exceptions_set = set(exceptions or [])
    covered = {t.operation_id for t in plan.tests}
    skip_reasons: dict[str, str] = {}
    for skip in plan.skips:
        skip_reasons.setdefault(skip.operation_id, skip.reason)

    gaps: list[CoverageGap] = []
    for operation in contract.operations:
        if operation.operation_id in covered or operation.operation_id in exceptions_set:
            continue
        reason = skip_reasons.get(operation.operation_id, "no test generated or declared for this operation")
        gaps.append(CoverageGap(operation.operation_id, reason))
    return gaps


def check_spec_coverage(plan: Plan, contract: ContractModel, exceptions: list[str] | None = None) -> None:
    gaps = find_coverage_gaps(plan, contract, exceptions)
    if gaps:
        raise CoverageGapError(gaps)


def find_coverage_guidance(project: "QAProject", plan: Plan) -> list[CoverageGuidance]:
    """Find meaningful missing check categories without inventing semantics.

    This is advisory. The zero-coverage gate above remains the only default
    coverage failure. Guidance is deterministic and follows spec/config
    evidence that a human can verify before enabling a behavioral rule.
    """
    rules_by_operation: dict[str, set[str]] = {}
    for test in plan.tests:
        rules_by_operation.setdefault(test.operation_id, set()).add(test.rule)

    async_ops = {item.start_operation for item in project.qa_config.async_jobs}
    rate_ops = {item.operation for item in project.qa_config.rate_limits}
    pagination_ops = {item.operation for item in project.qa_config.pagination}
    collection_ops = {item.operation for item in project.qa_config.collection_invariants}
    secured_exists = any(operation.auth_headers for operation in project.contract.operations)
    guidance: list[CoverageGuidance] = []

    for operation in project.contract.operations:
        rules = rules_by_operation.get(operation.operation_id, set())
        query_names = {
            parameter.name.lower()
            for parameter in operation.parameters
            if parameter.location == "query"
        }
        has_inputs = bool(operation.parameters or operation.request_body_schema)

        if has_inputs and not rules.intersection({"G2", "G3", "G6", "G12"}):
            guidance.append(
                CoverageGuidance(
                    operation.operation_id,
                    "negative_input",
                    "the operation accepts input but has no generated boundary, missing-required, "
                    "invalid-value, or malformed-body check",
                    "Add schema constraints/examples or a declared negative case for this operation.",
                )
            )
        if operation.auth_headers and "G13" not in rules:
            guidance.append(CoverageGuidance(
                operation.operation_id,
                "auth_enforcement",
                "the spec declares supported header authentication but no G13 check was generated",
                "Review the operation security requirement and add a declared missing-credential case if needed.",
            ))
        elif secured_exists and not operation.auth_headers:
            guidance.append(CoverageGuidance(
                operation.operation_id,
                "auth_contract",
                "other operations declare header authentication but this operation does not",
                "Confirm this operation is public; otherwise add its OpenAPI security requirement.",
            ))
        if "202" in operation.responses and operation.operation_id not in async_ops:
            guidance.append(CoverageGuidance(
                operation.operation_id,
                "async_job",
                "the operation declares HTTP 202 but no terminal job-state check is configured",
                f"async_jobs:\n  - start_operation: {operation.operation_id}\n    job_id_path: TODO\n    poll: {{ operation: TODO, path: {{ job_id: \"{{id}}\" }} }}\n    status_path: TODO\n    success_statuses: [TODO]",
            ))
        if "429" in operation.responses and operation.operation_id not in rate_ops:
            guidance.append(CoverageGuidance(
                operation.operation_id,
                "rate_limit",
                "the operation declares HTTP 429 but no bounded retry check is configured",
                f"rate_limits:\n  - operation: {operation.operation_id}\n    retry_attempts: 1\n    retry_statuses: [TODO]",
            ))
        pagination_names = query_names.intersection(
            {"page", "offset", "cursor", "limit", "per_page", "page_size"}
        )
        if pagination_names and operation.operation_id not in pagination_ops:
            guidance.append(CoverageGuidance(
                operation.operation_id,
                "pagination",
                f"pagination-like query parameters are present: {sorted(pagination_names)}",
                f"pagination:\n  - operation: {operation.operation_id}\n    page_parameter: TODO\n    items_path: TODO\n    item_id_path: TODO",
            ))
        collection_names = query_names.intersection({"sort", "order", "filter", "status"})
        if collection_names and operation.operation_id not in collection_ops:
            guidance.append(CoverageGuidance(
                operation.operation_id,
                "collection_invariant",
                f"collection-semantics query parameters are present: {sorted(collection_names)}",
                f"collection_invariants:\n  - operation: {operation.operation_id}\n    query: {{ TODO: TODO }}\n    items_path: TODO\n    item_id_path: TODO",
            ))

    transition_resources = {item.resource for item in project.resources.transitions}
    for resource_name, resource in project.resources.resources.items():
        create_operation = resource.created_by[0]
        if resource.read is not None and resource.lifecycle is None:
            guidance.append(CoverageGuidance(
                create_operation,
                "resource_lifecycle",
                f"resource {resource_name!r} has create/read/cleanup mappings but lifecycle coverage is not enabled",
                f"resources:\n  {resource_name}:\n    lifecycle: {{}}",
            ))
        if resource.read is not None and resource_name not in transition_resources:
            guidance.append(CoverageGuidance(
                create_operation,
                "state_transition",
                f"resource {resource_name!r} can be read but has no declared allowed/forbidden transition workflow",
                f"transitions:\n  - resource: {resource_name}\n    allowed: {{ operation: TODO }}\n    forbidden: {{ operation: TODO }}\n    final_expect: {{ status: 200, body: {{ status: TODO }} }}",
            ))

    return guidance


def check_required_coverage_guidance(project: "QAProject", plan: Plan) -> None:
    """Promote only named guidance categories into an explicit CI gate."""
    required = set(project.qa_config.coverage_guidance_required)
    if not required:
        return
    remaining = [item for item in find_coverage_guidance(project, plan) if item.category in required]
    if remaining:
        raise RequiredCoverageGuidanceError(remaining)
