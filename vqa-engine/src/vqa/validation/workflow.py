"""Workflow execution: runs a declared case's multi-step workflow, resolving
${bindings} from earlier steps' `save`d values before each step, and running
the expectation matcher on any step that declares `expect`.

Note on this module living under validation/: unlike contract_check.py,
latency_check.py and expectation.py, this one is NOT a pure function -- it
drives the actual step-by-step execution the build doc asks for ("execute
steps in order via the M4 transport layer"). To keep it unit-testable
without a live server (per the M5 test list), the actual network call is
INJECTED as a `send` callable rather than hard-wired to execution.transport;
production code passes a real transport-backed sender, tests pass a stub
that returns hand-built Response objects.

If any step fails, that step's test is marked Failed but the case's
top-level `cleanup` is still attempted afterward (by the caller, via
`run_cleanup`), using whatever bindings were captured before the failure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..baseline import build_baseline
from ..baseline.qa_data import QAData
from ..config import ResourcesConfig
from ..contract import ContractModel, Operation
from ..execution.bindings import BindingError, extract_json_path, resolve_value
from ..execution.request_exec import merge_body
from ..execution.transport import Response, TransportError
from .expectation import check_expectation
from .model import CheckResult

SendFn = Callable[[Operation, dict[str, Any]], Response]


@dataclass
class WorkflowStepResult:
    operation_id: str
    request: dict[str, Any]
    response: Optional[Response]
    check_result: Optional[CheckResult]
    error: Optional[str]


@dataclass
class WorkflowResult:
    status: str  # "Pass" | "Fail"
    steps: list[WorkflowStepResult] = field(default_factory=list)
    saved_values: dict[str, Any] = field(default_factory=dict)


def _build_step_request(
    step: dict[str, Any],
    operation: Operation,
    qa_data: QAData,
    resources: ResourcesConfig,
    extra_headers: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    baseline = build_baseline(operation, qa_data, resources)
    # A step's own `remove_headers` must stick even against the environment's
    # own default headers (e.g. an API key) -- merge those in HERE, where the
    # removal list is known, rather than after the fact.
    remove_headers = set(step.get("remove_headers", []))
    env_headers = {k: v for k, v in (extra_headers or {}).items() if k not in remove_headers}
    headers = {k: v for k, v in baseline.headers.items() if k not in remove_headers}
    return {
        "path": {**baseline.path, **step.get("path", {})},
        "query": {**baseline.query, **step.get("query", {})},
        "headers": {**env_headers, **headers, **step.get("headers", {})},
        "body": merge_body(baseline.body, step.get("body")),
    }


def run_workflow(
    steps: list[dict[str, Any]],
    contract: ContractModel,
    resources: ResourcesConfig,
    qa_data: QAData,
    send: SendFn,
    run_id: str,
    resolve_fixtures: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
    extra_headers: Optional[dict[str, str]] = None,
) -> WorkflowResult:
    resolve_fixtures = resolve_fixtures or (lambda r: r)
    saved: dict[str, Any] = {}
    step_results: list[WorkflowStepResult] = []
    overall_status = "Pass"

    for step in steps:
        operation = contract.get(step["operation"])
        request = _build_step_request(step, operation, qa_data, resources, extra_headers)
        try:
            request = resolve_fixtures(request)
            request = resolve_value(request, {**saved, "run_id": run_id})
        except (BindingError, TransportError) as exc:
            step_results.append(WorkflowStepResult(operation.operation_id, request, None, None, str(exc)))
            overall_status = "Fail"
            break

        response: Optional[Response] = None
        error: Optional[str] = None
        check_result: Optional[CheckResult] = None

        try:
            response = send(operation, request)
        except TransportError as exc:
            error = str(exc)
            overall_status = "Fail"

        if response is not None and step.get("expect") is not None:
            try:
                # Resolve ${saved_value} references (e.g. "this event's
                # previous_event_id equals an EARLIER step's event_id") --
                # `saved` already holds everything captured by prior steps
                # at this point, since steps run in order.
                resolved_expect = resolve_value(step["expect"], {**saved, "run_id": run_id})
            except BindingError as exc:
                check_result = None
                error = f"expect block: {exc}"
                overall_status = "Fail"
            else:
                check_result = check_expectation(resolved_expect, response)
                if not check_result.passed:
                    overall_status = "Fail"

        if response is not None and step.get("save"):
            for local_name, json_path in step["save"].items():
                try:
                    saved[local_name] = extract_json_path(response.body, json_path)
                except BindingError as exc:
                    error = f"save {{{local_name}: {json_path}}} failed: {exc}"
                    overall_status = "Fail"

        step_results.append(WorkflowStepResult(operation.operation_id, request, response, check_result, error))

        if error is not None:
            break  # stop the sequence; caller still attempts case-level cleanup with `saved`

    return WorkflowResult(status=overall_status, steps=step_results, saved_values=saved)


def run_cleanup(
    cleanup_def: Optional[dict[str, Any]],
    saved_values: dict[str, Any],
    contract: ContractModel,
    send: SendFn,
    run_id: str,
    extra_headers: Optional[dict[str, str]] = None,
) -> Optional[str]:
    """Runs a case's top-level `cleanup` using whatever bindings were
    captured. Returns an error string on failure, None on success/no-op."""
    if cleanup_def is None:
        return None
    try:
        operation = contract.get(cleanup_def["operation"])
        request = {
            "path": cleanup_def.get("path", {}),
            "query": cleanup_def.get("query", {}),
            "headers": dict(extra_headers or {}),
            "body": cleanup_def.get("body") or None,
        }
        request = resolve_value(request, {**saved_values, "run_id": run_id})
        response = send(operation, request)
        if not (200 <= response.status < 300):
            return f"cleanup {operation.operation_id} returned {response.status}"
        return None
    except (BindingError, TransportError) as exc:
        return f"cleanup failed: {exc}"
