"""Builds TestDefinition entries for declared cases from cases/*.yaml,
appended after all generated (G1/G2/G3) tests.

Locked, deterministic order: files alphabetical by filename, cases within a
file in file order (LoadedCases.iter_in_order already guarantees this -- see
config/loader.py). A case using `operations`/`operations.all_except` expands
into one test per matching operationId.

ID scheme (locked): "case.<file>.<slug>" for a single case, or
"case.<file>.<slug>.<operationId>" for an expanded one. `<file>` is the case
file's stem (no extension).
"""

from __future__ import annotations

from typing import Any, Optional

from ..baseline import build_baseline
from ..baseline.qa_data import QAData
from ..config import CaseDef, LoadedCases, ResourcesConfig, case_slug
from ..contract import ContractModel
from ..execution.request_exec import merge_body
from ..rules.model import RuleResult, TestDefinition, expectation_metadata
from ..rules.request_ops import baseline_to_request


def _expect_to_json(expect) -> Optional[dict[str, Any]]:
    if expect is None:
        return None
    return {"status": expect.status, "body": expect.body}


def _workflow_to_json(workflow, contract: ContractModel) -> tuple[Optional[list[dict[str, Any]]], list[str]]:
    if workflow is None:
        return None, []
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, step in enumerate(workflow):
        expect = _expect_to_json(step.expect)
        expectation_source = "authored workflow expectation"
        expectation_confidence = "authored"
        if expect is None:
            statuses = contract.get(step.operation).success_statuses
            if len(statuses) == 1:
                expect = {"status": int(statuses[0]), "body": {}}
                expectation_source = "single declared success response"
                expectation_confidence = "declared"
            else:
                errors.append(
                    f"workflow step {index + 1} ({step.operation}) has no expectation and "
                    f"declares {len(statuses)} success statuses"
                )
                expectation_source = "unresolved"
                expectation_confidence = "unresolved"
        rows.append({
            "operation": step.operation,
            "path": step.path,
            "body": step.body,
            "query": step.query,
            "headers": step.headers,
            "remove_headers": step.remove_headers,
            "save": step.save,
            "expect": expect,
            "expectation_source": expectation_source,
            "expectation_confidence": expectation_confidence,
        })
    return rows, errors


def _cleanup_to_json(cleanup) -> Optional[dict[str, Any]]:
    if cleanup is None:
        return None
    return {"operation": cleanup.operation, "path": cleanup.path, "body": cleanup.body, "query": cleanup.query}


def _management_metadata(case: CaseDef) -> dict[str, Any]:
    return {key: value for key, value in {
        "severity": case.severity, "priority": case.priority,
        "preconditions": case.preconditions, "expected_state": case.expected_state,
        "failure_assertions": case.failure_assertions, "evidence_requirements": case.evidence,
    }.items() if value not in (None, [])}


_FIXTURE_BLOCKED_SUFFIX = " needs a bound fixture -- none configured in resources.yaml"


def _unresolved_blocked_reasons(blocked_reasons: list[str], case_path: dict[str, Any]) -> list[str]:
    """A bare baseline's blocked_reasons reflect the OPERATION alone, built
    before the case's own path/query/body overrides are even known --
    baseline/builder.py's docstring is explicit that only an unbound path
    parameter can ever produce one. A case supplying its own literal value
    for that exact parameter makes the request fully resolvable without any
    fixture, so that reason no longer applies -- it needs to be dropped here,
    the one place that knows both the baseline's complaint and the case's
    own override. Matching is deliberately narrow: only a reason in the
    builder's one known fixed shape is parsed; anything else is left as-is
    rather than guessed at."""
    remaining = []
    for reason in blocked_reasons:
        if reason.endswith(_FIXTURE_BLOCKED_SUFFIX):
            field_path = reason[: -len(_FIXTURE_BLOCKED_SUFFIX)]
            if field_path.startswith("path.") and field_path[len("path.") :] in case_path:
                continue  # the case's own override resolves this field -- no longer blocked
        remaining.append(reason)
    return remaining


def _build_single_case_request(
    operation_id: str,
    case: CaseDef,
    contract: ContractModel,
    qa_data: QAData,
    resources: ResourcesConfig,
) -> tuple[dict[str, Any], bool, Optional[str]]:
    operation = contract.get(operation_id)
    baseline = build_baseline(operation, qa_data, resources)
    request = baseline_to_request(baseline)
    request["path"] = {**request["path"], **case.path}
    request["query"] = {**request["query"], **case.query}
    request["body"] = merge_body(request["body"], case.body)
    for header_name in case.remove_headers:
        request["headers"].pop(header_name, None)
    request["headers"] = {**request["headers"], **case.headers}

    remaining_reasons = _unresolved_blocked_reasons(baseline.blocked_reasons, case.path)
    blocked = len(remaining_reasons) > 0
    blocked_reason = "; ".join(remaining_reasons) if remaining_reasons else None
    return request, blocked, blocked_reason


def build_declared_case_tests(
    cases: LoadedCases,
    contract: ContractModel,
    qa_data: QAData,
    resources: ResourcesConfig,
) -> RuleResult:
    result = RuleResult()
    all_operation_ids = [op.operation_id for op in contract.operations]

    for filename, case in cases.iter_in_order():
        file_stem = filename.rsplit(".", 1)[0]
        slug = case_slug(case.name)

        if case.workflow is not None:
            test_id = f"case.{file_stem}.{slug}"
            workflow_steps, workflow_errors = _workflow_to_json(case.workflow, contract)
            result.tests.append(
                TestDefinition(
                    test_id=test_id,
                    operation_id=case.workflow[0].operation,
                    rule="declared_case",
                    request={},
                    expected_status=None,
                    blocked=bool(workflow_errors),
                    blocked_reason="; ".join(workflow_errors) if workflow_errors else None,
                    metadata={
                        "kind": "workflow",
                        "case_name": case.name,
                        "source": case.source,
                        "workflow_steps": workflow_steps,
                        "cleanup": _cleanup_to_json(case.cleanup),
                        **_management_metadata(case),
                    },
                )
            )
            continue

        expanded = case.is_expandable
        operation_ids = [case.operation] if case.operation is not None else case.expand_operation_ids(all_operation_ids)
        expect_json = _expect_to_json(case.expect)

        for operation_id in operation_ids:
            request, blocked, blocked_reason = _build_single_case_request(
                operation_id, case, contract, qa_data, resources
            )
            test_id = (
                f"case.{file_stem}.{slug}.{operation_id}" if expanded else f"case.{file_stem}.{slug}"
            )
            result.tests.append(
                TestDefinition(
                    test_id=test_id,
                    operation_id=operation_id,
                    rule="declared_case",
                    request=request,
                    expected_status=expect_json["status"] if expect_json else None,
                    blocked=blocked,
                    blocked_reason=blocked_reason,
                    metadata={
                        "kind": "single",
                        "expanded": expanded,
                        "case_name": case.name,
                        "source": case.source,
                        "expect": expect_json,
                        **expectation_metadata("authored", "authored declared-case expectation"),
                        "remove_headers": list(case.remove_headers),
                        **_management_metadata(case),
                    },
                )
            )

    return result
