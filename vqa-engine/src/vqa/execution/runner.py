"""Runs ONE plan entry end-to-end: resolve fixtures/bindings, send the
request(s), validate the response(s) against the full validation stack
(G4 contract check, G5 latency, expectation match), clean up whatever was
created, and produce a redacted TestResult.

Kept independent of pytest so it's directly unit/integration-testable; the
pytest plugin (pytest_plugin/plugin.py) is a thin wrapper translating its
outcome into pass/skip/fail.

Three shapes of plan entry:
  - "generated" (G1/G2/G3/G6) or a declared "single" case: one call, resolved
    the usual baseline-plus-override way, checked against the operation's
    own declared status/schema (G4) plus its expected status/body (declared
    cases only) plus latency (G5).
  - a declared "workflow" case: delegated to validation/workflow.py, which
    runs each step and follows its own expectation matcher per step; this
    runner additionally runs G4 against every step's response and folds
    that into the final verdict, since G4 applies to every response in
    every test, generated or declared, worklow steps included.
  - a generated "cross_tenant" case (G7, V2 M9): builds a resource as the
    primary tenant, then makes two read calls -- one as the primary tenant
    against a genuinely nonexistent id (the reference for "what does
    'doesn't exist' look like here"), one as the SECONDARY tenant against
    the real id -- and compares them. No baseline/override machinery
    involved; see validation/cross_tenant_check.py for the comparison.

Cleanup covers two kinds of resources, both in reverse creation order:
  1. Anything a FIXTURE built as a precondition for this test.
  2. Anything the TEST'S OWN call created (e.g. a G1 happy-path test for a
     create operation, or a workflow's own steps) -- detected by checking
     whether the operation is a resource's `created_by` and the call
     actually succeeded.
A cleanup failure is reported (appended to the result's error), never
silently swallowed.
"""

from __future__ import annotations

from typing import Any, Optional

from ..baseline import build_baseline
from ..baseline.qa_data import QAData
from ..config import ResourcesConfig
from ..contract import ContractModel, Operation
from ..results import TestResult
from ..results.classifier import classify, safe_check
from ..rules.request_ops import set_at
from ..validation import (
    check_contract,
    check_cross_tenant_isolation,
    check_error_envelope,
    check_expectation,
    check_latency,
)
from ..validation.workflow import run_cleanup as run_workflow_cleanup
from ..validation.workflow import run_workflow
from .bindings import BindingError, extract_json_path, resolve_value
from .fixtures import FixtureBuilder, ResourceLedger, _find_placeholders, _fixture_resource_type
from .redact import redact_request, redact_response_body, redact_response_headers
from .request_exec import execute, merge_body
from .transport import Response, Transport, TransportError
from .ui import UIRuntime, run_ui_test


def _substitute_id(value: Any, resource_id: Any) -> Any:
    if isinstance(value, dict):
        return {k: _substitute_id(v, resource_id) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_id(v, resource_id) for v in value]
    if isinstance(value, str):
        return value.replace("{id}", str(resource_id))
    return value


def _record_own_creation(
    ledger: ResourceLedger, response: Optional[Response], operation: Operation, resources: ResourcesConfig
) -> None:
    if response is None or not (200 <= response.status < 300):
        return
    for resource_name, resource_def in resources.resources.items():
        if operation.operation_id in resource_def.created_by:
            try:
                resource_id = extract_json_path(response.body, resource_def.id)
                ledger.record(operation.operation_id, resource_name, resource_id)
            except BindingError:
                pass  # this call's response didn't actually contain the id


def _drop_self_cleaned_entries(
    ledger: ResourceLedger,
    resources: ResourcesConfig,
    operation: Operation,
    request: dict[str, Any],
    response: Optional[Response],
) -> None:
    """Removes ledger entries the test's OWN call already cleaned up.

    Happens whenever a resource's cleanup operation IS the operation under
    test (e.g. testing `revokeCode` itself on a fixture-built code): the
    test call already revokes it; draining the ledger afterward would call
    the exact same cleanup a second time on an already-cleaned-up resource,
    which a real API will legitimately reject (e.g. 409 "already revoked")
    -- turning a test that actually passed into a false Fail.
    """
    if response is None or not (200 <= response.status < 300):
        return
    path_values = {str(v) for v in request.get("path", {}).values()}
    ledger.entries = [
        entry
        for entry in ledger.entries
        if not (
            resources.resources[entry.resource_name].cleanup.operation == operation.operation_id
            and str(entry.resource_id) in path_values
        )
    ]


def _drain_ledger(
    ledger: ResourceLedger,
    resources: ResourcesConfig,
    contract: ContractModel,
    transport: Transport,
    extra_headers: Optional[dict[str, str]] = None,
) -> list[str]:
    errors: list[str] = []
    for entry in ledger.in_reverse_creation_order():
        resource_def = resources.resources[entry.resource_name]
        cleanup_op = contract.get(resource_def.cleanup.operation)
        cleanup_request = {
            "path": _substitute_id(resource_def.cleanup.path, entry.resource_id),
            "query": _substitute_id(resource_def.cleanup.query, entry.resource_id),
            "headers": dict(extra_headers or {}),
            "body": _substitute_id(resource_def.cleanup.body, entry.resource_id) or None,
        }
        try:
            resp = execute(transport, cleanup_op, cleanup_request)
            if not (200 <= resp.status < 300):
                errors.append(
                    f"cleanup {cleanup_op.operation_id} for {entry.resource_name}="
                    f"{entry.resource_id} returned {resp.status}"
                )
        except TransportError as exc:
            errors.append(
                f"cleanup {cleanup_op.operation_id} for {entry.resource_name}="
                f"{entry.resource_id} failed: {exc}"
            )
    return errors


def _blocked_result(test_def: dict[str, Any], contract: ContractModel, sensitive_fields: list[str]) -> TestResult:
    metadata = dict(test_def.get("metadata", {}))
    if contract.has(test_def["operation_id"]):
        operation = contract.get(test_def["operation_id"])
        metadata.setdefault("module", operation.tags[0] if operation.tags else "")
        metadata.setdefault("endpoint", f"{operation.method} {operation.path}")
    return TestResult(
        test_id=test_def["test_id"],
        operation_id=test_def["operation_id"],
        rule=test_def["rule"],
        status="Blocked",
        expected_status=test_def.get("expected_status"),
        actual_status=None,
        elapsed_ms=None,
        request=redact_request(test_def["request"], sensitive_fields),
        response=None,
        error=test_def.get("blocked_reason"),
        metadata=metadata,
    )


def _run_single_call(
    test_def: dict[str, Any],
    contract: ContractModel,
    resources: ResourcesConfig,
    qa_data: QAData,
    transport: Transport,
    run_id: str,
    sensitive_fields: list[str],
    latency_thresholds_ms: dict[str, float],
    extra_headers: Optional[dict[str, str]],
    error_envelope_schema: Optional[dict[str, Any]] = None,
) -> TestResult:
    operation = contract.get(test_def["operation_id"])
    ledger = ResourceLedger()
    fixture_builder = FixtureBuilder(transport, contract, resources, qa_data, ledger, headers=extra_headers)

    try:
        request = fixture_builder.resolve_request(test_def["request"])
        request = resolve_value(request, {"run_id": run_id})
    except (BindingError, TransportError) as exc:
        # A FIXTURE's own setup call failed (e.g. it returned an error
        # response with none of the fields the resource's `id` pointer
        # expects) or a transport error occurred while building it. This
        # test never got to run at all -- that's Blocked, not a Fail
        # against the operation under test, and it must not crash the run
        # with a raw traceback (a bug in the fixture chain is still not the
        # same as a defect in the operation this test targets).
        cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
        reason = f"could not build a required fixture: {exc}"
        if cleanup_errors:
            reason = "; ".join([reason] + cleanup_errors)
        return TestResult(
            test_id=test_def["test_id"],
            operation_id=test_def["operation_id"],
            rule=test_def["rule"],
            status="Blocked",
            expected_status=test_def.get("expected_status"),
            actual_status=None,
            elapsed_ms=None,
            request=redact_request(test_def["request"], sensitive_fields),
            response=None,
            error=reason,
            metadata=test_def.get("metadata", {}),
        )

    metadata = {
        **test_def.get("metadata", {}),
        # Reporting (M7) reads results.json only, never the spec -- so the
        # Module/Endpoint columns' source data has to travel here.
        "module": operation.tags[0] if operation.tags else "",
        "endpoint": f"{operation.method} {operation.path}",
    }
    # Merge in the environment's own headers (e.g. an API key) so what we
    # record is the LITERAL request transmitted, headers included -- never a
    # re-typed or partial version of it (build doc §10.3). A declared case's
    # `remove_headers` must stick even against the environment's own
    # defaults -- that's the whole point of a "missing API key" case.
    removed = set(metadata.get("remove_headers", []))
    env_headers = {k: v for k, v in (extra_headers or {}).items() if k not in removed}
    request["headers"] = {**env_headers, **request.get("headers", {})}
    expect = metadata.get("expect") or {"status": test_def.get("expected_status")}

    response: Optional[Response] = None
    engine_error: Optional[str] = None
    transport_error: Optional[str] = None
    contract_result = expectation_result = latency_result = error_envelope_result = None

    try:
        response = execute(transport, operation, request)
        _record_own_creation(ledger, response, operation, resources)
        contract_result, contract_err = safe_check(check_contract, operation, request, response, contract)
        error_envelope_result, envelope_err = safe_check(check_error_envelope, response, error_envelope_schema)
        expectation_result, expect_err = safe_check(check_expectation, expect, response)
        threshold = latency_thresholds_ms.get(operation.operation_id)
        latency_result, latency_err = safe_check(check_latency, response.elapsed_ms, threshold)
        engine_error = contract_err or envelope_err or expect_err or latency_err
    except TransportError as exc:
        transport_error = str(exc)
    finally:
        _drop_self_cleaned_entries(ledger, resources, operation, request, response)
        cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)

    if response is None:
        status, reason = "Fail", transport_error
    else:
        verdict = classify(
            contract_result,
            expectation_result,
            latency_result,
            engine_error=engine_error,
            error_envelope_result=error_envelope_result,
        )
        status, reason = verdict.status, verdict.reason

    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
        if status == "Pass":
            status = "Fail"

    redacted_response = None
    if response is not None:
        redacted_response = {
            "status": response.status,
            "headers": redact_response_headers(response.headers, sensitive_fields),
            "body": redact_response_body(response.body, sensitive_fields),
        }

    return TestResult(
        test_id=test_def["test_id"],
        operation_id=test_def["operation_id"],
        rule=test_def["rule"],
        status=status,
        expected_status=expect.get("status"),
        actual_status=response.status if response else None,
        elapsed_ms=response.elapsed_ms if response else None,
        request=redact_request(request, sensitive_fields),
        response=redacted_response,
        error=reason,
        metadata=metadata,
    )


def _run_idempotency_case(
    test_def: dict[str, Any],
    contract: ContractModel,
    resources: ResourcesConfig,
    qa_data: QAData,
    transport: Transport,
    run_id: str,
    sensitive_fields: list[str],
    extra_headers: Optional[dict[str, str]],
    error_envelope_schema: Optional[dict[str, Any]],
) -> TestResult:
    """G8: resolve the request ONCE (any fixture placeholder is built a
    single time), then send the exact same resolved request TWICE. The
    first call must return the operation's own happy status -- otherwise
    there's nothing meaningful to test idempotency against. The second
    call is checked against the plan's expected_status (the project's
    configured idempotency_conflict_status)."""
    operation = contract.get(test_def["operation_id"])
    metadata = dict(test_def.get("metadata", {}))
    first_call_expected = metadata.get("first_call_expected_status")
    conflict_status = test_def.get("expected_status")

    ledger = ResourceLedger()
    fixture_builder = FixtureBuilder(transport, contract, resources, qa_data, ledger, headers=extra_headers)

    try:
        request = fixture_builder.resolve_request(test_def["request"])
        request = resolve_value(request, {"run_id": run_id})
    except (BindingError, TransportError) as exc:
        cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
        reason = f"could not build a required fixture: {exc}"
        if cleanup_errors:
            reason = "; ".join([reason] + cleanup_errors)
        return TestResult(
            test_id=test_def["test_id"],
            operation_id=test_def["operation_id"],
            rule="G8",
            status="Blocked",
            expected_status=conflict_status,
            actual_status=None,
            elapsed_ms=None,
            request=redact_request(test_def["request"], sensitive_fields),
            response=None,
            error=reason,
            metadata=metadata,
        )

    metadata["module"] = operation.tags[0] if operation.tags else ""
    metadata["endpoint"] = f"{operation.method} {operation.path}"
    removed = set(metadata.get("remove_headers", []))
    env_headers = {k: v for k, v in (extra_headers or {}).items() if k not in removed}
    request["headers"] = {**env_headers, **request.get("headers", {})}

    response1: Optional[Response] = None
    response2: Optional[Response] = None
    transport_error: Optional[str] = None
    engine_error: Optional[str] = None
    contract_result1 = envelope_result1 = contract_result2 = envelope_result2 = None

    try:
        response1 = execute(transport, operation, request)
        _record_own_creation(ledger, response1, operation, resources)
        contract_result1, err1 = safe_check(check_contract, operation, request, response1, contract)
        envelope_result1, eerr1 = safe_check(check_error_envelope, response1, error_envelope_schema)

        response2 = execute(transport, operation, request)
        _record_own_creation(ledger, response2, operation, resources)
        contract_result2, err2 = safe_check(check_contract, operation, request, response2, contract)
        envelope_result2, eerr2 = safe_check(check_error_envelope, response2, error_envelope_schema)

        engine_error = err1 or eerr1 or err2 or eerr2
    except TransportError as exc:
        transport_error = str(exc)
    finally:
        # Checked against response1 (the FIRST call), not response2: when the
        # operation under test IS a resource's own cleanup operation (e.g.
        # deleteWidget), call 1 is what actually performed that cleanup
        # successfully -- call 2 is deliberately a repeat, expected to
        # conflict, and must not be mistaken for "the cleanup never
        # happened." Draining the ledger afterward would otherwise call
        # cleanup a THIRD time on an already-gone resource, turning a
        # genuinely correct idempotency Pass into a false Fail.
        _drop_self_cleaned_entries(ledger, resources, operation, request, response1)
        cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)

    if response1 is None or response2 is None:
        status, reason = "Fail", transport_error
    elif engine_error:
        status, reason = "EngineError", engine_error
    elif contract_result1 is not None and not contract_result1.passed:
        status, reason = "Fail", f"first call: {contract_result1.reason}"
    elif envelope_result1 is not None and not envelope_result1.passed:
        status, reason = "Fail", f"first call: {envelope_result1.reason}"
    elif first_call_expected is not None and response1.status != first_call_expected:
        status, reason = (
            "Fail",
            f"first call returned HTTP {response1.status}, expected {first_call_expected} -- "
            f"can't test idempotency without a successful initial call",
        )
    elif contract_result2 is not None and not contract_result2.passed:
        status, reason = "Fail", f"repeat call: {contract_result2.reason}"
    elif envelope_result2 is not None and not envelope_result2.passed:
        status, reason = "Fail", f"repeat call: {envelope_result2.reason}"
    elif conflict_status is not None and response2.status != conflict_status:
        status, reason = "Fail", f"repeat call returned HTTP {response2.status}, expected {conflict_status}"
    else:
        status, reason = "Pass", None

    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
        if status == "Pass":
            status = "Fail"

    redacted_response2 = None
    if response2 is not None:
        redacted_response2 = {
            "status": response2.status,
            "headers": redact_response_headers(response2.headers, sensitive_fields),
            "body": redact_response_body(response2.body, sensitive_fields),
        }
    if response1 is not None:
        metadata["first_call"] = {
            "status": response1.status,
            "body": redact_response_body(response1.body, sensitive_fields),
        }

    return TestResult(
        test_id=test_def["test_id"],
        operation_id=test_def["operation_id"],
        rule="G8",
        status=status,
        expected_status=conflict_status,
        actual_status=response2.status if response2 else None,
        elapsed_ms=response2.elapsed_ms if response2 else None,
        request=redact_request(request, sensitive_fields),
        response=redacted_response2,
        error=reason,
        metadata=metadata,
    )


def _run_workflow_case(
    test_def: dict[str, Any],
    contract: ContractModel,
    resources: ResourcesConfig,
    qa_data: QAData,
    transport: Transport,
    run_id: str,
    sensitive_fields: list[str],
    extra_headers: Optional[dict[str, str]],
    error_envelope_schema: Optional[dict[str, Any]] = None,
) -> TestResult:
    metadata = dict(test_def.get("metadata", {}))
    steps = metadata["workflow_steps"]
    representative_op = contract.get(test_def["operation_id"])
    metadata["module"] = representative_op.tags[0] if representative_op.tags else ""
    metadata["endpoint"] = f"{representative_op.method} {representative_op.path}"
    ledger = ResourceLedger()
    fixture_builder = FixtureBuilder(transport, contract, resources, qa_data, ledger, headers=extra_headers)

    def send(operation: Operation, request: dict[str, Any]) -> Response:
        response = execute(transport, operation, request)
        _record_own_creation(ledger, response, operation, resources)
        _drop_self_cleaned_entries(ledger, resources, operation, request, response)
        return response

    workflow_result = run_workflow(
        steps,
        contract,
        resources,
        qa_data,
        send,
        run_id,
        resolve_fixtures=fixture_builder.resolve_request,
        extra_headers=extra_headers,
    )

    # G4 (and G11, if configured) apply to every response in every test,
    # workflow steps included.
    contract_failure = None
    for step in workflow_result.steps:
        if step.response is None:
            continue
        step_operation = contract.get(step.operation_id)
        result, engine_err = safe_check(check_contract, step_operation, step.request, step.response, contract)
        if engine_err:
            contract_failure = contract_failure or f"G4 engine error on step {step.operation_id}: {engine_err}"
        elif not result.passed and contract_failure is None:
            contract_failure = f"step {step.operation_id}: {result.reason}"

        if contract_failure is None:
            envelope_result, envelope_err = safe_check(check_error_envelope, step.response, error_envelope_schema)
            if envelope_err:
                contract_failure = f"G11 engine error on step {step.operation_id}: {envelope_err}"
            elif not envelope_result.passed:
                contract_failure = f"step {step.operation_id}: {envelope_result.reason}"

    cleanup_error = run_workflow_cleanup(
        metadata.get("cleanup"), workflow_result.saved_values, contract, send, run_id, extra_headers=extra_headers
    )
    cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
    if cleanup_error:
        cleanup_errors = [cleanup_error] + cleanup_errors

    if contract_failure is not None:
        status, reason = "Fail", contract_failure
    elif workflow_result.status == "Fail":
        failing_step = next((s for s in workflow_result.steps if s.error or (s.check_result and not s.check_result.passed)), None)
        reason = failing_step.error if failing_step and failing_step.error else (
            failing_step.check_result.reason if failing_step and failing_step.check_result else "workflow failed"
        )
        status = "Fail"
    else:
        status, reason = "Pass", None

    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
        if status == "Pass":
            status = "Fail"

    last_step = workflow_result.steps[-1] if workflow_result.steps else None
    last_response = last_step.response if last_step else None

    return TestResult(
        test_id=test_def["test_id"],
        operation_id=test_def["operation_id"],
        rule=test_def["rule"],
        status=status,
        expected_status=None,
        actual_status=last_response.status if last_response else None,
        elapsed_ms=last_response.elapsed_ms if last_response else None,
        request=redact_request(last_step.request, sensitive_fields) if last_step else {},
        response=(
            {
                "status": last_response.status,
                "headers": redact_response_headers(last_response.headers, sensitive_fields),
                "body": redact_response_body(last_response.body, sensitive_fields),
            }
            if last_response is not None
            else None
        ),
        error=reason,
        metadata={
            **metadata,
            "steps": [
                {
                    "operation_id": s.operation_id,
                    "request": redact_request(s.request, sensitive_fields),
                    "response": (
                        {
                            "status": s.response.status,
                            "headers": redact_response_headers(s.response.headers, sensitive_fields),
                            "body": redact_response_body(s.response.body, sensitive_fields),
                        }
                        if s.response is not None
                        else None
                    ),
                    "error": s.error,
                }
                for s in workflow_result.steps
            ],
            "saved_values": workflow_result.saved_values,
        },
    )


# A synthetic id that is guaranteed to never be a real resource's id -- used
# to establish "what does a genuine not-found response look like here",
# independent of any particular project's id format.
_CROSS_TENANT_NONEXISTENT_ID = "qa-cross-tenant-nonexistent-00000000"


def _read_request_for(read_def, resource_id: Any) -> dict[str, Any]:
    return {
        "path": _substitute_id(read_def.path, resource_id),
        "query": _substitute_id(read_def.query, resource_id),
        "headers": {},
        "body": _substitute_id(read_def.body, resource_id) or None,
    }


def _run_cross_tenant_case(
    test_def: dict[str, Any],
    contract: ContractModel,
    resources: ResourcesConfig,
    qa_data: QAData,
    transport: Transport,
    sensitive_fields: list[str],
    extra_headers: Optional[dict[str, str]],
    secondary_tenant_headers: Optional[dict[str, str]],
) -> TestResult:
    metadata = dict(test_def.get("metadata", {}))
    resource_name = metadata["resource_name"]
    resource_def = resources.resources[resource_name]
    read_operation = contract.get(resource_def.read.operation)

    metadata["module"] = read_operation.tags[0] if read_operation.tags else ""
    metadata["endpoint"] = f"{read_operation.method} {read_operation.path}"

    if not secondary_tenant_headers:
        # config/loader.py's cross-validation should already have caught a
        # missing secondary_tenant_headers for any environment with a
        # tenant_scoped resource -- this is a defensive fallback, not the
        # primary guard, e.g. if this is ever called directly rather than
        # through a fully-validated QAProject.
        return TestResult(
            test_id=test_def["test_id"],
            operation_id=test_def["operation_id"],
            rule="G7",
            status="Blocked",
            expected_status=None,
            actual_status=None,
            elapsed_ms=None,
            request={},
            response=None,
            error="no secondary_tenant_headers configured for this environment",
            metadata=metadata,
        )

    ledger = ResourceLedger()
    fixture_builder = FixtureBuilder(transport, contract, resources, qa_data, ledger, headers=extra_headers)

    try:
        build_result = fixture_builder.build(resource_name)
    except (KeyError, BindingError, TransportError) as exc:
        cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
        reason = f"could not build tenant-scoped resource {resource_name!r}: {exc}"
        if cleanup_errors:
            reason = "; ".join([reason] + cleanup_errors)
        return TestResult(
            test_id=test_def["test_id"],
            operation_id=test_def["operation_id"],
            rule="G7",
            status="Blocked",
            expected_status=None,
            actual_status=None,
            elapsed_ms=None,
            request={},
            response=None,
            error=reason,
            metadata=metadata,
        )

    real_id = build_result.resource_id
    reference_response: Optional[Response] = None
    actual_response: Optional[Response] = None
    transport_error: Optional[str] = None
    engine_error: Optional[str] = None

    try:
        reference_response = execute(
            transport, read_operation, _read_request_for(resource_def.read, _CROSS_TENANT_NONEXISTENT_ID),
            extra_headers=extra_headers,
        )
        actual_response = execute(
            transport, read_operation, _read_request_for(resource_def.read, real_id),
            extra_headers=secondary_tenant_headers,
        )
    except TransportError as exc:
        transport_error = str(exc)
    finally:
        cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)

    if transport_error is not None:
        status, reason = "Fail", transport_error
    else:
        check, engine_error = safe_check(check_cross_tenant_isolation, reference_response, actual_response)
        if engine_error:
            status, reason = "EngineError", engine_error
        else:
            status, reason = ("Pass", None) if check.passed else ("Fail", check.reason)

    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
        if status == "Pass":
            status = "Fail"

    redacted_response = None
    if actual_response is not None:
        redacted_response = {
            "status": actual_response.status,
            "headers": redact_response_headers(actual_response.headers, sensitive_fields),
            "body": redact_response_body(actual_response.body, sensitive_fields),
        }
    if reference_response is not None:
        metadata["reference_response"] = {
            "status": reference_response.status,
            "body": redact_response_body(reference_response.body, sensitive_fields),
        }

    return TestResult(
        test_id=test_def["test_id"],
        operation_id=test_def["operation_id"],
        rule="G7",
        status=status,
        expected_status=None,
        actual_status=actual_response.status if actual_response else None,
        elapsed_ms=actual_response.elapsed_ms if actual_response else None,
        request=redact_request(_read_request_for(resource_def.read, real_id), sensitive_fields),
        response=redacted_response,
        error=reason,
        metadata=metadata,
    )


def _capture_created_resource(
    resources: ResourcesConfig, ledger: ResourceLedger, captured: dict[str, str], operation_id: str, response: Response
) -> None:
    if not (200 <= response.status < 300):
        return
    for resource_name, resource_def in resources.resources.items():
        if operation_id in resource_def.created_by and resource_name not in captured:
            try:
                resource_id = extract_json_path(response.body, resource_def.id)
            except BindingError:
                continue
            captured[resource_name] = resource_id
            ledger.record(operation_id, resource_name, resource_id)


def _run_partial_failure_case(
    test_def: dict[str, Any],
    contract: ContractModel,
    resources: ResourcesConfig,
    qa_data: QAData,
    transport: Transport,
    sensitive_fields: list[str],
    extra_headers: Optional[dict[str, str]],
    error_envelope_schema: Optional[dict[str, Any]],
) -> TestResult:
    metadata = dict(test_def.get("metadata", {}))
    fixture_name = metadata["fixture_name"]
    steps = resources.fixtures[fixture_name]
    injection = resources.transactional_integrity[fixture_name]
    after_step = injection.after_step
    failing_index = after_step + 1
    failing_step = steps[failing_index]
    failing_operation = contract.get(failing_step.operation)

    metadata["module"] = failing_operation.tags[0] if failing_operation.tags else ""
    metadata["endpoint"] = f"{failing_operation.method} {failing_operation.path}"

    ledger = ResourceLedger()
    captured: dict[str, str] = {}

    def _build_request(step, override=None) -> dict[str, Any]:
        operation = contract.get(step.operation)
        baseline = build_baseline(operation, qa_data, resources)
        request = {
            "path": {**baseline.path, **step.path},
            "query": {**baseline.query, **step.query},
            "headers": dict(baseline.headers),
            "body": merge_body(baseline.body, step.body),
        }
        if override is not None:
            request = {
                "path": {**request["path"], **override.path},
                "query": {**request["query"], **override.query},
                "headers": request["headers"],
                "body": merge_body(request["body"], override.body),
            }
        for field_path, ref_fixture_name in _find_placeholders(request).items():
            target_type = _fixture_resource_type(resources, ref_fixture_name)
            if target_type is None or target_type not in captured:
                raise BindingError(
                    f"G9 partial-failure injection for fixture {fixture_name!r} needs "
                    f"{step.operation!r}'s {field_path} filled by fixture {ref_fixture_name!r}, but that's "
                    f"not something this sequence already produced -- only self-reference within "
                    f"{fixture_name!r}'s own steps is supported"
                )
            request = set_at(request, field_path, captured[target_type])
        return request

    responses: list[Response] = []
    status: str
    reason: Optional[str]

    try:
        for i in range(after_step + 1):
            step = steps[i]
            operation = contract.get(step.operation)
            request = _build_request(step)
            response = execute(transport, operation, request, extra_headers=extra_headers)
            responses.append(response)
            _capture_created_resource(resources, ledger, captured, step.operation, response)
            if not (200 <= response.status < 300):
                cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
                reason = (
                    f"setup step {i} ({step.operation}) failed with HTTP {response.status} before "
                    f"reaching the injection point -- can't test partial-failure recovery"
                )
                if cleanup_errors:
                    reason = "; ".join([reason] + cleanup_errors)
                return TestResult(
                    test_id=test_def["test_id"],
                    operation_id=test_def["operation_id"],
                    rule="G9",
                    status="Blocked",
                    expected_status=None,
                    actual_status=response.status,
                    elapsed_ms=response.elapsed_ms,
                    request=redact_request(request, sensitive_fields),
                    response={
                        "status": response.status,
                        "headers": redact_response_headers(response.headers, sensitive_fields),
                        "body": redact_response_body(response.body, sensitive_fields),
                    },
                    error=reason,
                    metadata=metadata,
                )

        injected_request = _build_request(failing_step, override=injection.override)
        injected_response = execute(transport, failing_operation, injected_request, extra_headers=extra_headers)
        responses.append(injected_response)

        if 200 <= injected_response.status < 300:
            status = "Fail"
            reason = (
                f"the failure injected at step {failing_index} ({failing_step.operation}) unexpectedly "
                f"SUCCEEDED (HTTP {injected_response.status}) -- resources.yaml's "
                f"transactional_integrity.{fixture_name}.override isn't actually invalid"
            )
            retry_response = None
        else:
            retry_request = _build_request(failing_step)
            retry_response = execute(transport, failing_operation, retry_request, extra_headers=extra_headers)
            responses.append(retry_response)
            _capture_created_resource(resources, ledger, captured, failing_step.operation, retry_response)

            recovered = 200 <= retry_response.status < 300
            acceptable = (
                injection.acceptable_conflict_status is not None
                and retry_response.status == injection.acceptable_conflict_status
            )
            envelope_result, envelope_engine_err = safe_check(
                check_error_envelope, retry_response, error_envelope_schema
            )
            if envelope_engine_err:
                status, reason = "EngineError", envelope_engine_err
            elif (recovered or acceptable) and not envelope_result.passed:
                status, reason = "Fail", f"retry response: {envelope_result.reason}"
            elif recovered or acceptable:
                status, reason = "Pass", None
            else:
                status = "Fail"
                reason = (
                    f"retrying step {failing_index} ({failing_step.operation}) after the injected failure "
                    f"returned HTTP {retry_response.status} -- neither a clean recovery nor the documented "
                    f"acceptable_conflict_status ({injection.acceptable_conflict_status}); this may indicate "
                    f"an orphaned/stuck resource"
                )
    except (BindingError, TransportError) as exc:
        cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
        reason = str(exc)
        if cleanup_errors:
            reason = "; ".join([reason] + cleanup_errors)
        last = responses[-1] if responses else None
        return TestResult(
            test_id=test_def["test_id"],
            operation_id=test_def["operation_id"],
            rule="G9",
            status="Blocked",
            expected_status=None,
            actual_status=last.status if last else None,
            elapsed_ms=last.elapsed_ms if last else None,
            request={},
            response=None,
            error=reason,
            metadata=metadata,
        )

    cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
        if status == "Pass":
            status = "Fail"

    last_response = responses[-1] if responses else None
    metadata["steps"] = [
        {"status": r.status, "body": redact_response_body(r.body, sensitive_fields)} for r in responses
    ]

    return TestResult(
        test_id=test_def["test_id"],
        operation_id=test_def["operation_id"],
        rule="G9",
        status=status,
        expected_status=None,
        actual_status=last_response.status if last_response else None,
        elapsed_ms=last_response.elapsed_ms if last_response else None,
        request=redact_request(injected_request, sensitive_fields),
        response=(
            {
                "status": last_response.status,
                "headers": redact_response_headers(last_response.headers, sensitive_fields),
                "body": redact_response_body(last_response.body, sensitive_fields),
            }
            if last_response is not None
            else None
        ),
        error=reason,
        metadata=metadata,
    )


def run_test(
    test_def: dict[str, Any],
    contract: ContractModel,
    resources: ResourcesConfig,
    qa_data: QAData,
    transport: Transport,
    run_id: str,
    sensitive_fields: list[str],
    extra_headers: Optional[dict[str, str]] = None,
    latency_thresholds_ms: Optional[dict[str, float]] = None,
    error_envelope_schema: Optional[dict[str, Any]] = None,
    secondary_tenant_headers: Optional[dict[str, str]] = None,
    ui_runtime: Optional[UIRuntime] = None,
) -> TestResult:
    if test_def.get("blocked"):
        return _blocked_result(test_def, contract, sensitive_fields)

    if test_def.get("metadata", {}).get("kind") in ("ui_page", "ui_case"):
        return run_ui_test(test_def, ui_runtime)

    metadata = test_def.get("metadata", {})
    if metadata.get("kind") == "workflow":
        return _run_workflow_case(
            test_def, contract, resources, qa_data, transport, run_id, sensitive_fields, extra_headers,
            error_envelope_schema=error_envelope_schema,
        )
    if metadata.get("kind") == "cross_tenant":
        return _run_cross_tenant_case(
            test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers,
            secondary_tenant_headers,
        )
    if metadata.get("kind") == "idempotency":
        return _run_idempotency_case(
            test_def, contract, resources, qa_data, transport, run_id, sensitive_fields, extra_headers,
            error_envelope_schema,
        )
    if metadata.get("kind") == "partial_failure":
        return _run_partial_failure_case(
            test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers,
            error_envelope_schema,
        )

    return _run_single_call(
        test_def,
        contract,
        resources,
        qa_data,
        transport,
        run_id,
        sensitive_fields,
        latency_thresholds_ms or {},
        extra_headers,
        error_envelope_schema=error_envelope_schema,
    )
