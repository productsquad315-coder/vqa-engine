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

import json
import time
from typing import Any, Optional

from ..baseline import build_baseline
from ..baseline.qa_data import QAData
from ..baseline.validity import validate_positive_request
from ..config import AsyncJobDef, CollectionInvariantDef, MethodEnforcementDef, PaginationDef, RateLimitDef, ResourcesConfig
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
from .fixtures import FixtureBuilder, ResourceLedger, _find_placeholders, _fixture_resource_type, inject_generated_id
from .ledger_journal import journal_event, new_ref
from .redact import collect_secret_values, redact_request, redact_response_body, redact_response_headers, scrub_deep, scrub_text
from .request_exec import RequestConstructionError, execute, merge_body, merge_cookies, render_path, with_cookies
from .transport import Response, Transport, TransportError


_EXPECTATION_CONFIDENCE = {"declared", "authored", "inferred", "unresolved"}


def _trusted_expectation(metadata: dict[str, Any]) -> bool:
    """Resolve expectation trust without breaking plans from older Govi Testing Engine versions."""
    confidence = metadata.get("expectation_confidence")
    if confidence in _EXPECTATION_CONFIDENCE:
        return confidence in {"declared", "authored"}

    # Legacy plans used only this boolean. Preserve that verdict exactly.
    legacy_trusted = metadata.get("expectation_trusted")
    if legacy_trusted is not None:
        return bool(legacy_trusted)

    # Before confidence metadata existed, explicit authored expectations and
    # provenance strings were treated as trusted. Keep old saved plans stable.
    return bool(metadata.get("expect") or metadata.get("expectation_source"))


class _TrafficRecorder:
    """Transport proxy that remembers every secret value the run sent or
    received, so run_test can scrub them out of ANY result the runner built
    (failure reasons, step bodies, evidence) without each runner having to
    thread its own list of responses through."""

    def __init__(self, transport: Transport, sensitive_fields: list[str], *header_sets: Optional[dict[str, str]]):
        self._transport = transport
        self._sensitive_fields = sensitive_fields
        self.secrets: set[str] = set()
        for headers in header_sets:
            self.secrets |= collect_secret_values(sensitive_fields, headers=headers)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._transport, name)

    def send(self, method: str, path: str, **kwargs: Any) -> Response:
        body = kwargs.get("json_body")
        for key in ("form_body", "multipart_body"):
            if isinstance(kwargs.get(key), dict):
                body = kwargs[key]
        self.secrets |= collect_secret_values(self._sensitive_fields, headers=kwargs.get("headers"), body=body)
        query = kwargs.get("query")
        if isinstance(query, dict):
            self.secrets |= collect_secret_values(self._sensitive_fields, body=query)
        response = self._transport.send(method, path, **kwargs)
        self.secrets |= collect_secret_values(self._sensitive_fields, headers=response.headers, body=response.body)
        return response


_scrub_deep = scrub_deep


# A multi-megabyte response body is validated in full but not stored in
# full: results.json and the reports would balloon (and an Excel cell holds
# 32k characters anyway).
_MAX_STORED_BODY_CHARS = 256 * 1024


def _cap_bodies(node: Any) -> Any:
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key == "body" and value is not None:
                text = value if isinstance(value, str) else json.dumps(value, default=str)
                if len(text) > _MAX_STORED_BODY_CHARS:
                    value = {
                        "__truncated__": f"{len(text)} characters; only the first 1000 are stored",
                        "preview": text[:1000],
                    }
            out[key] = _cap_bodies(value)
        return out
    if isinstance(node, list):
        return [_cap_bodies(v) for v in node]
    return node


def _ensure_expectation_source(result: TestResult) -> None:
    """Every failure states where its expectation came from. Runners that
    derive none of their own get the most honest fallback."""
    if result.status != "Fail" and result.cause != "needs review":
        return
    if result.metadata.get("expect"):
        fallback = ("authored", "expectation authored in the test case")
    else:
        fallback = ("unresolved", f"built-in {result.rule} check; no expectation was declared in the contract or authored")
    result.metadata.setdefault("expectation_confidence", fallback[0])
    result.metadata.setdefault("expectation_source", fallback[1])


def _finish_result(result: TestResult, secrets: set[str]) -> TestResult:
    """Last stop for every non-UI result: scrub secret values out of all of
    its free text and structured fields, and make sure a non-passing result
    states WHY (cause) and WHAT was observed (evidence) in the same shape
    whichever runner produced it."""
    result.error = _scrub_deep(result.error, secrets)
    result.request = _scrub_deep(result.request, secrets)
    result.response = _scrub_deep(result.response, secrets)
    result.metadata = _scrub_deep(result.metadata, secrets)
    result.evidence = _scrub_deep(result.evidence, secrets)
    result.response = _cap_bodies(result.response)
    result.metadata = _cap_bodies(result.metadata)
    evidence = result.evidence
    _ensure_expectation_source(result)
    cleanup = evidence.get("cleanup")
    if not isinstance(cleanup, dict):
        meta_cleanup = result.metadata.get("cleanup")
        cleanup = meta_cleanup if isinstance(meta_cleanup, dict) else None
    cleanup_failed = bool(cleanup) and cleanup.get("passed") is False
    evidence.setdefault("request_sent", result.actual_status is not None or result.response is not None)
    evidence.setdefault("response_received", result.response is not None)
    if result.status in ("Fail", "EngineError") and "failed_assertions" not in evidence:
        # The verdict reason names only the first failing check; every runner
        # records each check's outcome, so list ALL of them in priority order.
        failed = [
            {"check": name, "reason": evidence[name].get("reason") or f"{name} check failed"}
            for name in ("contract", "error_envelope", "expectation", "latency")
            if isinstance(evidence.get(name), dict) and evidence[name].get("passed") is False
        ]
        if cleanup_failed:
            errors = cleanup.get("errors") if isinstance(cleanup.get("errors"), list) else []
            failed.append({"check": "cleanup", "reason": "; ".join(map(str, errors)) or "cleanup did not complete"})
        if failed:
            evidence["failed_assertions"] = failed
    if result.cause is None and result.status in ("Fail", "Blocked", "EngineError"):
        if result.status == "EngineError":
            result.cause = "engine"
        elif cleanup_failed:
            result.cause = "cleanup"
        elif isinstance(evidence.get("transport"), dict) and evidence["transport"].get("passed") is False:
            result.cause = "environment"
        elif result.status == "Blocked":
            result.cause = "test data"
        else:
            result.cause = "API behavior"
    return result


def _substitute_id(value: Any, resource_id: Any) -> Any:
    if isinstance(value, dict):
        return {k: _substitute_id(v, resource_id) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_id(v, resource_id) for v in value]
    if isinstance(value, str):
        return value.replace("{id}", str(resource_id))
    return value


def _finalize_request(request: dict[str, Any], run_id: str) -> dict[str, Any]:
    """For runners that build a request straight from a baseline (rather than
    through FixtureBuilder.resolve_request): fills `${run_id}` and refuses to
    send a `<fixture:...>` placeholder, which would otherwise reach the wire
    as a literal value."""
    request = resolve_value(request, {"run_id": run_id})
    leftovers = _find_placeholders(request)
    if leftovers:
        raise BindingError(
            "request still contains unresolved fixture placeholder(s) "
            + ", ".join(f"{path} -> {name!r}" for path, name in leftovers.items())
            + "; set the value explicitly in this check's configuration"
        )
    return request


def _special_blocked(
    test_def: dict[str, Any], rule: str, reason: str, metadata: dict[str, Any], sensitive_fields: list[str],
    request: Optional[dict[str, Any]] = None,
) -> TestResult:
    return TestResult(
        test_def["test_id"], test_def["operation_id"], rule, "Blocked", None, None, None,
        redact_request(request, sensitive_fields) if request else {}, None, reason, metadata,
        cause="test data", evidence={"request_sent": False},
    )


def _record_own_creation(
    ledger: ResourceLedger, response: Optional[Response], operation: Operation, resources: ResourcesConfig,
    generated_ids: Optional[dict[str, Any]] = None,
) -> list[str]:
    errors: list[str] = []
    if response is None or not (200 <= response.status < 300):
        return errors
    generated_ids = generated_ids or {}
    for resource_name, resource_def in resources.resources.items():
        if operation.operation_id in resource_def.created_by:
            if resource_name in generated_ids:
                # Part 1 of the client-settable-id fix: Govi Testing Engine generated and
                # sent this id itself, so it is the exact id regardless of
                # whether (or how) the response happens to echo it back.
                ledger.record(operation.operation_id, resource_name, generated_ids[resource_name])
                continue
            try:
                resource_id = extract_json_path(response.body, resource_def.id)
                ledger.record(operation.operation_id, resource_name, resource_id)
            except BindingError as exc:
                ledger.record_unidentified(operation.operation_id, resource_name, str(exc))
                errors.append(
                    f"successful {operation.operation_id} response did not expose cleanup id "
                    f"{resource_def.id!r} for resource {resource_name!r}: {exc}"
                )
    return errors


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
    # Only entries sharing an id with the request's path can match, so look
    # those up instead of scanning (and rebuilding) a ledger that can hold
    # thousands of live resources after every successful test.
    dropped = {
        id(entry) for entry in ledger.entries_for_ids(path_values)
        if resources.resources[entry.resource_name].cleanup.operation == operation.operation_id
    }
    if not dropped:
        return
    kept = []
    for entry in ledger.entries:
        if id(entry) in dropped:
            journal_event(
                "cleanup_succeeded", ref=entry.ref, operation_id=operation.operation_id,
                resource_name=entry.resource_name, resource_id=entry.resource_id,
                status=response.status, via="test_call",
            )
        else:
            kept.append(entry)
    ledger.entries = kept


def _verify_absent_after_cleanup(
    entry, resource_def, contract: ContractModel, transport: Transport, extra_headers: Optional[dict[str, str]],
) -> Optional[str]:
    """Direct post-delete read, only for a resource that opted into absence
    semantics (`read` + `lifecycle`). Returns an error if it is still readable;
    a read the engine cannot build or send proves nothing either way."""
    if resource_def.read is None or resource_def.lifecycle is None:
        return None
    try:
        read_op = contract.get(resource_def.read.operation)
        resp = execute(transport, read_op, {
            "path": _substitute_id(resource_def.read.path, entry.resource_id),
            "query": _substitute_id(resource_def.read.query, entry.resource_id),
            "headers": dict(extra_headers or {}),
            "body": _substitute_id(resource_def.read.body, entry.resource_id) or None,
        })
    except Exception:
        return None
    fields = dict(
        ref=entry.ref, operation_id=read_op.operation_id, resource_name=entry.resource_name,
        resource_id=entry.resource_id, status=resp.status,
    )
    if resp.status == resource_def.lifecycle.not_found_status:
        journal_event("absent_verified", **fields)
        return None
    if 200 <= resp.status < 300:
        message = (
            f"cleanup left {entry.resource_name}={entry.resource_id} readable: "
            f"HTTP {resp.status}, expected {resource_def.lifecycle.not_found_status}"
        )
        journal_event("still_readable", reason=message, **fields)
        return message
    return None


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
        event_fields = dict(
            ref=entry.ref, operation_id=cleanup_op.operation_id,
            resource_name=entry.resource_name, resource_id=entry.resource_id,
        )
        journal_event("cleanup_attempted", **event_fields)
        try:
            resp = execute(transport, cleanup_op, cleanup_request)
            if not (200 <= resp.status < 300):
                message = (
                    f"cleanup {cleanup_op.operation_id} for {entry.resource_name}="
                    f"{entry.resource_id} returned {resp.status}"
                )
                errors.append(message)
                journal_event("cleanup_failed", status=resp.status, reason=message, **event_fields)
            else:
                journal_event("cleanup_succeeded", status=resp.status, **event_fields)
                still_there = _verify_absent_after_cleanup(entry, resource_def, contract, transport, extra_headers)
                if still_there:
                    errors.append(still_there)
        except Exception as exc:  # one broken cleanup must not skip the remaining resources
            message = (
                f"cleanup {cleanup_op.operation_id} for {entry.resource_name}="
                f"{entry.resource_id} failed: {exc}"
            )
            errors.append(message)
            journal_event("cleanup_failed", reason=message, **event_fields)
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
        cause="configuration",
        evidence={
            "readiness": {"passed": False, "reason": test_def.get("blocked_reason")},
            "request_sent": False,
        },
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
    fixture_builder = FixtureBuilder(transport, contract, resources, qa_data, ledger, headers=extra_headers, run_id=run_id)

    try:
        request = fixture_builder.resolve_request(test_def["request"])
        request = resolve_value(request, {"run_id": run_id})
        # Part 1 of the client-settable-id fix: when this operation ITSELF
        # creates a resource with a `generated_id` (e.g. the G1 happy-path
        # test for the create operation, not a dependent fixture build),
        # Govi Testing Engine generates and sends that id directly instead of leaving it to
        # the operation's own (possibly absent) qa-data default.
        request, generated_ids = inject_generated_id(resources, operation.operation_id, request)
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
            cause="test data",
            evidence={
                "fixture_setup": {"passed": False, "reason": str(exc)},
                "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
                "request_sent": False,
            },
        )
    except Exception:
        # A fixture built before the failure must not outlive it.
        _drain_ledger(ledger, resources, contract, transport, extra_headers)
        raise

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

    if test_def["rule"] == "G1":
        validity_errors = validate_positive_request(operation, request)
        missing_auth = [header for header in operation.auth_headers if not any(
            supplied.lower() == header.lower() for supplied in request["headers"]
        )]
        if missing_auth:
            validity_errors.append("authentication header is not configured: " + ", ".join(missing_auth))
        if validity_errors:
            cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
            reason = "generated request is not ready: " + "; ".join(validity_errors)
            if cleanup_errors:
                reason += "; cleanup: " + "; ".join(cleanup_errors)
            return TestResult(
                test_id=test_def["test_id"], operation_id=test_def["operation_id"],
                rule=test_def["rule"], status="Blocked",
                expected_status=test_def.get("expected_status"), actual_status=None,
                elapsed_ms=None, request=redact_request(request, sensitive_fields),
                response=None, error=reason, metadata=metadata,
                cause="test data" if not missing_auth else "configuration",
                evidence={
                    "request_validity": {"passed": False, "errors": validity_errors},
                    "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
                    "request_sent": False,
                },
            )

    response: Optional[Response] = None
    engine_error: Optional[str] = None
    transport_error: Optional[str] = None
    contract_result = expectation_result = latency_result = error_envelope_result = None
    creation_errors: list[str] = []
    failed_checks: tuple = ()
    construction_error: Optional[str] = None

    try:
        response = execute(transport, operation, request)
        creation_errors.extend(_record_own_creation(ledger, response, operation, resources, generated_ids))
        contract_result, contract_err = safe_check(check_contract, operation, request, response, contract)
        error_envelope_result, envelope_err = safe_check(check_error_envelope, response, error_envelope_schema)
        expectation_result, expect_err = safe_check(check_expectation, expect, response)
        threshold = latency_thresholds_ms.get(operation.operation_id)
        latency_result, latency_err = safe_check(check_latency, response.elapsed_ms, threshold)
        engine_error = contract_err or envelope_err or expect_err or latency_err
    except TransportError as exc:
        transport_error = str(exc)
    except RequestConstructionError as exc:
        construction_error = str(exc)
    finally:
        _drop_self_cleaned_entries(ledger, resources, operation, request, response)
        cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
        cleanup_errors = creation_errors + cleanup_errors

    if construction_error is not None:
        # The engine could not build a legal wire request: nothing was sent
        # and it says nothing about the API under test.
        reason = "; ".join([f"{operation.operation_id}: could not build a legal request: {construction_error}"] + cleanup_errors)
        return TestResult(
            test_id=test_def["test_id"], operation_id=test_def["operation_id"], rule=test_def["rule"],
            status="Blocked", expected_status=expect.get("status"), actual_status=None, elapsed_ms=None,
            request=redact_request(request, sensitive_fields), response=None, error=reason,
            metadata=metadata, cause="request construction",
            evidence={
                "request_validity": {"passed": False, "errors": [construction_error]},
                "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
                "request_sent": False,
            },
        )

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
        failed_checks = verdict.failed_checks

    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
        if status == "Pass":
            status = "Fail"

    # Failure reasons quote what the response (or request) actually held; a
    # value under a sensitive name must not survive in that free text.
    secrets = collect_secret_values(sensitive_fields, headers=request.get("headers"), body=request.get("body"))
    secrets |= collect_secret_values(sensitive_fields, headers=extra_headers)
    if response is not None:
        secrets |= collect_secret_values(sensitive_fields, headers=response.headers, body=response.body)
    reason = scrub_text(reason, secrets)

    # The verdict reason is only the FIRST failing check; keep every one so a
    # status mismatch shadowed by a schema failure is still visible.
    failed_assertions = [
        {"check": name, "reason": scrub_text(check.reason, secrets)} for name, check in failed_checks
    ]
    if cleanup_errors:
        failed_assertions.extend({"check": "cleanup", "reason": scrub_text(e, secrets)} for e in cleanup_errors)

    cause = None
    if cleanup_errors:
        cause = "cleanup"
    elif transport_error:
        cause = "environment"
    elif engine_error:
        cause = "engine"
    elif contract_result is not None and not contract_result.passed:
        cause = "contract mismatch"
    elif expectation_result is not None and not expectation_result.passed:
        cause = "API behavior" if _trusted_expectation(metadata) else "needs review"
    elif status == "Fail":
        cause = "needs review"

    redacted_response = None
    if response is not None:
        redacted_response = {
            "status": response.status,
            "headers": redact_response_headers(response.headers, sensitive_fields),
            "body": redact_response_body(response.body, sensitive_fields),
        }

    def _check_evidence(result):
        if result is None:
            return None
        return {"passed": result.passed, "reason": scrub_text(result.reason, secrets)}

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
        cause=cause,
        evidence={
            "request_validity": {"passed": True, "errors": []},
            "request_sent": True,
            "response_received": response is not None,
            "transport": {"passed": transport_error is None, "error": transport_error},
            "contract": _check_evidence(contract_result),
            "error_envelope": _check_evidence(error_envelope_result),
            "expectation": _check_evidence(expectation_result),
            "latency": _check_evidence(latency_result),
            "cleanup": {"passed": not cleanup_errors, "errors": [scrub_text(e, secrets) for e in cleanup_errors]},
            **({"failed_assertions": failed_assertions} if failed_assertions else {}),
        },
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
    fixture_builder = FixtureBuilder(transport, contract, resources, qa_data, ledger, headers=extra_headers, run_id=run_id)

    try:
        request = fixture_builder.resolve_request(test_def["request"])
        request = resolve_value(request, {"run_id": run_id})
        # Part 1 of the client-settable-id fix: generated ONCE, then the
        # exact same request (generated id included) is sent twice -- that
        # is the whole point of an idempotency probe.
        request, generated_ids = inject_generated_id(resources, operation.operation_id, request)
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
            cause="test data",
            evidence={
                "fixture_setup": {"passed": False, "reason": str(exc)},
                "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
                "request_sent": False,
            },
        )
    except Exception:
        _drain_ledger(ledger, resources, contract, transport, extra_headers)
        raise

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
    creation_errors: list[str] = []

    try:
        response1 = execute(transport, operation, request)
        creation_errors.extend(_record_own_creation(ledger, response1, operation, resources, generated_ids))
        contract_result1, err1 = safe_check(check_contract, operation, request, response1, contract)
        envelope_result1, eerr1 = safe_check(check_error_envelope, response1, error_envelope_schema)

        response2 = execute(transport, operation, request)
        creation_errors.extend(_record_own_creation(ledger, response2, operation, resources, generated_ids))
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
        cleanup_errors = creation_errors + cleanup_errors

    cause: Optional[str] = None
    if response1 is None or response2 is None:
        status, reason, cause = "Fail", transport_error, "environment"
    elif engine_error:
        status, reason, cause = "EngineError", engine_error, "engine"
    elif contract_result1 is not None and not contract_result1.passed:
        status, reason, cause = "Fail", f"first call: {contract_result1.reason}", "contract mismatch"
    elif envelope_result1 is not None and not envelope_result1.passed:
        status, reason, cause = "Fail", f"first call: {envelope_result1.reason}", "contract mismatch"
    elif first_call_expected is not None and response1.status != first_call_expected:
        # The generated first call may simply have been given bad data.
        status, reason, cause = (
            "Fail",
            f"first call returned HTTP {response1.status}, expected {first_call_expected} -- "
            f"can't test idempotency without a successful initial call",
            "needs review",
        )
    elif contract_result2 is not None and not contract_result2.passed:
        status, reason, cause = "Fail", f"repeat call: {contract_result2.reason}", "contract mismatch"
    elif envelope_result2 is not None and not envelope_result2.passed:
        status, reason, cause = "Fail", f"repeat call: {envelope_result2.reason}", "contract mismatch"
    elif conflict_status is not None and response2.status != conflict_status:
        status, reason, cause = (
            "Fail", f"repeat call returned HTTP {response2.status}, expected {conflict_status}", "API behavior",
        )
    else:
        status, reason = "Pass", None

    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
        if status == "Pass":
            status = "Fail"
        cause = "cleanup"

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
        cause=cause,
        evidence={
            "request_sent": response1 is not None,
            "response_received": response2 is not None,
            "transport": {"passed": transport_error is None, "error": transport_error},
            "first_call": {"status": response1.status if response1 else None},
            "repeat_call": {"status": response2.status if response2 else None},
            "contract": {"passed": all(r is None or r.passed for r in (contract_result1, contract_result2, envelope_result1, envelope_result2))},
            "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
        },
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
    creation_errors: list[str] = []
    fixture_builder = FixtureBuilder(transport, contract, resources, qa_data, ledger, headers=extra_headers, run_id=run_id)

    def send(operation: Operation, request: dict[str, Any]) -> Response:
        # Part 1 of the client-settable-id fix: a declared workflow step
        # that itself calls a create operation gets the same GOVI-generated,
        # GOVI-controlled id as every other direct create in the engine.
        request, generated_ids = inject_generated_id(resources, operation.operation_id, request)
        response = execute(transport, operation, request)
        creation_errors.extend(_record_own_creation(ledger, response, operation, resources, generated_ids))
        _drop_self_cleaned_entries(ledger, resources, operation, request, response)
        return response

    def validate_step(operation: Operation, request: dict[str, Any], response: Response):
        contract_result, contract_error = safe_check(check_contract, operation, request, response, contract)
        if contract_error is not None or (contract_result is not None and not contract_result.passed):
            return contract_result, contract_error
        envelope_result, envelope_error = safe_check(check_error_envelope, response, error_envelope_schema)
        if envelope_error is not None or (envelope_result is not None and not envelope_result.passed):
            return envelope_result, envelope_error
        return contract_result, None

    try:
        workflow_result = run_workflow(
            steps,
            contract,
            resources,
            qa_data,
            send,
            run_id,
            resolve_fixtures=fixture_builder.resolve_request,
            extra_headers=extra_headers,
            validate_response=validate_step,
        )
    except Exception:
        # Whatever the workflow had already created must not outlive it.
        _drain_ledger(ledger, resources, contract, transport, extra_headers)
        raise

    # G4 (and G11, if configured) apply to every response in every test,
    # workflow steps included.
    contract_failure = None
    for step in workflow_result.steps:
        if step.response is None:
            continue
        if step.contract_error:
            contract_failure = contract_failure or f"contract engine error on step {step.operation_id}: {step.contract_error}"
        elif step.contract_result is not None and not step.contract_result.passed and contract_failure is None:
            contract_failure = f"step {step.operation_id}: {step.contract_result.reason}"

    cleanup_error = run_workflow_cleanup(
        metadata.get("cleanup"), workflow_result.saved_values, contract, send, run_id, extra_headers=extra_headers
    )
    cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
    cleanup_errors = creation_errors + cleanup_errors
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

    secrets = collect_secret_values(sensitive_fields, headers=extra_headers)
    for step_result in workflow_result.steps:
        secrets |= collect_secret_values(
            sensitive_fields, headers=step_result.request.get("headers"), body=step_result.request.get("body")
        )
        if step_result.response is not None:
            secrets |= collect_secret_values(
                sensitive_fields, headers=step_result.response.headers, body=step_result.response.body
            )
    reason = scrub_text(reason, secrets)

    if cleanup_errors:
        cause = "cleanup"
    elif contract_failure is not None:
        cause = "contract mismatch"
    elif workflow_result.status == "Fail":
        cause = "API behavior"
    else:
        cause = None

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
                    "error": scrub_text(s.error, secrets),
                    "expectation": redact_response_body(s.expectation, sensitive_fields),
                    "expectation_source": s.expectation_source,
                    "expectation_check": ({"passed": s.check_result.passed, "reason": scrub_text(s.check_result.reason, secrets)}
                                          if s.check_result is not None else None),
                    "contract_check": ({"passed": s.contract_result.passed, "reason": scrub_text(s.contract_result.reason, secrets)}
                                       if s.contract_result is not None else None),
                    "contract_error": scrub_text(s.contract_error, secrets),
                }
                for s in workflow_result.steps
            ],
            "saved_values": redact_response_body(workflow_result.saved_values, sensitive_fields),
            "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
        },
        cause=cause,
        evidence={
            "request_sent": bool(workflow_result.steps),
            "first_failing_step": next((
                index + 1 for index, step in enumerate(workflow_result.steps)
                if step.error or step.contract_error
                or (step.contract_result is not None and not step.contract_result.passed)
                or (step.check_result is not None and not step.check_result.passed)
            ), None),
            "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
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
    run_id: Optional[str] = None,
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
            cause="configuration",
            evidence={"request_sent": False, "readiness": {"passed": False, "reason": "no secondary_tenant_headers"}},
        )

    ledger = ResourceLedger()
    fixture_builder = FixtureBuilder(transport, contract, resources, qa_data, ledger, headers=extra_headers, run_id=run_id)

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
            cause="test data",
            evidence={
                "fixture_setup": {"passed": False, "reason": str(exc)},
                "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
                "request_sent": False,
            },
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

    check = None
    cause: Optional[str] = None
    if transport_error is not None:
        status, reason, cause = "Fail", transport_error, "environment"
    else:
        check, engine_error = safe_check(check_cross_tenant_isolation, reference_response, actual_response)
        if engine_error:
            status, reason, cause = "EngineError", engine_error, "engine"
        else:
            status, reason = ("Pass", None) if check.passed else ("Fail", check.reason)
            cause = None if check.passed else "API behavior"

    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
        if status == "Pass":
            status = "Fail"
        cause = "cleanup"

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
            "headers": redact_response_headers(reference_response.headers, sensitive_fields),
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
        cause=cause,
        evidence={
            "request_sent": reference_response is not None or actual_response is not None,
            "response_received": actual_response is not None,
            "transport": {"passed": transport_error is None, "error": transport_error},
            "reference_status": reference_response.status if reference_response else None,
            "cross_tenant_status": actual_response.status if actual_response else None,
            "isolation": {"passed": check.passed, "reason": check.reason} if check is not None else None,
            "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
        },
    )


def _capture_created_resource(
    resources: ResourcesConfig, ledger: ResourceLedger, captured: dict[str, str], operation_id: str, response: Response,
    generated_ids: Optional[dict[str, Any]] = None,
) -> None:
    if not (200 <= response.status < 300):
        return
    generated_ids = generated_ids or {}
    for resource_name, resource_def in resources.resources.items():
        if operation_id in resource_def.created_by:
            if resource_name in generated_ids:
                resource_id = generated_ids[resource_name]
            else:
                try:
                    resource_id = extract_json_path(response.body, resource_def.id)
                except BindingError as exc:
                    ledger.record_unidentified(operation_id, resource_name, str(exc))
                    continue
            # Every created resource is ledgered for cleanup, even a second
            # one of a type already captured (e.g. an injected failure that
            # unexpectedly succeeded); only the first is used as a binding.
            captured.setdefault(resource_name, resource_id)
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
    run_id: Optional[str] = None,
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
        request = with_cookies({
            "path": {**baseline.path, **step.path},
            "query": {**baseline.query, **step.query},
            "headers": dict(baseline.headers),
            "body": merge_body(baseline.body, step.body),
        }, baseline)
        if override is not None:
            carried = {k: v for k, v in request.items() if k == "cookies"}
            request = {
                "path": {**request["path"], **override.path},
                "query": {**request["query"], **override.query},
                "headers": request["headers"],
                "body": merge_body(request["body"], override.body),
                **carried,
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
        if run_id is not None:
            request = resolve_value(request, {"run_id": run_id})
        # Part 1 of the client-settable-id fix: a G9 step can itself be a
        # resource's create operation.
        request, generated = inject_generated_id(resources, step.operation, request, exclude=frozenset(captured))
        return request, generated

    responses: list[Response] = []
    injected_response: Optional[Response] = None
    retry_response: Optional[Response] = None
    state_response: Optional[Response] = None
    state_check_passed: Optional[bool] = None
    status: str
    reason: Optional[str]
    fail_cause: Optional[str] = None

    try:
        for i in range(after_step + 1):
            step = steps[i]
            operation = contract.get(step.operation)
            request, step_generated = _build_request(step)
            response = execute(transport, operation, request, extra_headers=extra_headers)
            responses.append(response)
            _capture_created_resource(resources, ledger, captured, step.operation, response, step_generated)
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
                    cause="cleanup" if cleanup_errors else "test data",
                    evidence={
                        "request_sent": True,
                        "response_received": True,
                        "setup_step": {"index": i, "operation": step.operation, "status": response.status},
                        "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
                    },
                )

        injected_request, injected_generated = _build_request(failing_step, override=injection.override)
        injected_response = execute(transport, failing_operation, injected_request, extra_headers=extra_headers)
        responses.append(injected_response)
        _capture_created_resource(resources, ledger, captured, failing_step.operation, injected_response, injected_generated)

        if 200 <= injected_response.status < 300:
            status = "Fail"
            fail_cause = "needs review"  # the configured override may simply not be invalid
            reason = (
                f"the failure injected at step {failing_index} ({failing_step.operation}) unexpectedly "
                f"SUCCEEDED (HTTP {injected_response.status}) -- resources.yaml's "
                f"transactional_integrity.{fixture_name}.override isn't actually invalid"
            )
        else:
            retry_request, retry_generated = _build_request(failing_step)
            retry_response = execute(transport, failing_operation, retry_request, extra_headers=extra_headers)
            responses.append(retry_response)
            _capture_created_resource(resources, ledger, captured, failing_step.operation, retry_response, retry_generated)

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
                fail_cause = "contract mismatch"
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

            state_check = injection.state_check
            if state_check is not None and (recovered or acceptable):
                state_request, _ = _build_request(state_check)
                state_operation = contract.get(state_check.operation)
                state_response = execute(
                    transport, state_operation, state_request, extra_headers=extra_headers
                )
                responses.append(state_response)
                state_expectation = state_check.expect or {}
                state_result, state_engine_err = safe_check(
                    check_expectation, state_expectation, state_response
                )
                if state_engine_err:
                    status, reason = "EngineError", state_engine_err
                    fail_cause = None
                elif not state_result.passed:
                    status, reason = "Fail", f"post-recovery state check: {state_result.reason}"
                    state_check_passed = False
                else:
                    state_check_passed = True
    except (BindingError, TransportError) as exc:
        cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
        reason = str(exc)
        if cleanup_errors:
            reason = "; ".join([reason] + cleanup_errors)
        last = responses[-1] if responses else None
        is_transport = isinstance(exc, TransportError)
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
            cause="cleanup" if cleanup_errors else ("environment" if is_transport else "test data"),
            evidence={
                "request_sent": bool(responses) or is_transport,
                "transport": {"passed": not is_transport, "error": str(exc) if is_transport else None},
                "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
            },
        )
    except Exception:
        _drain_ledger(ledger, resources, contract, transport, extra_headers)
        raise

    cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
        if status == "Pass":
            status = "Fail"

    last_response = responses[-1] if responses else None
    metadata["steps"] = [
        {
            "status": r.status,
            "headers": redact_response_headers(r.headers, sensitive_fields),
            "body": redact_response_body(r.body, sensitive_fields),
        }
        for r in responses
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
        cause=(
            "cleanup" if cleanup_errors else
            "engine" if status == "EngineError" else
            fail_cause if status == "Fail" and fail_cause else
            "API behavior" if status == "Fail" and injected_response is not None else
            "environment" if status == "Blocked" else None
        ),
        evidence={
            "request_sent": bool(responses),
            "response_received": bool(responses),
            "injection": {"status": injected_response.status if injected_response else None},
            "recovery_retry": {"status": retry_response.status if retry_response else None},
            "direct_state_check": {
                "configured": injection.state_check is not None,
                "status": state_response.status if state_response else None,
                "passed": state_check_passed,
            },
            "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
        },
    )


def _run_lifecycle_case(
    test_def: dict[str, Any],
    contract: ContractModel,
    resources: ResourcesConfig,
    qa_data: QAData,
    transport: Transport,
    sensitive_fields: list[str],
    extra_headers: Optional[dict[str, str]],
    run_id: str = "",
) -> TestResult:
    """G14: create a resource, read it, delete it, then prove it is gone.

    This deliberately operates from explicit resource configuration. A
    lifecycle check must never infer a destructive endpoint from a path.
    """
    metadata = dict(test_def.get("metadata", {}))
    resource_name = metadata["resource_name"]
    resource = resources.resources[resource_name]
    assert resource.read is not None and resource.lifecycle is not None

    create_operation = contract.get(resource.created_by[0])
    read_operation = contract.get(resource.read.operation)
    delete_operation = contract.get(resource.cleanup.operation)
    metadata["module"] = create_operation.tags[0] if create_operation.tags else ""
    metadata["endpoint"] = f"{create_operation.method} {create_operation.path}"

    baseline = build_baseline(create_operation, qa_data, resources)
    if baseline.blocked:
        return TestResult(
            test_id=test_def["test_id"], operation_id=test_def["operation_id"], rule="G14",
            status="Blocked", expected_status=None, actual_status=None, elapsed_ms=None,
            request={}, response=None,
            error=f"could not build lifecycle create request: {baseline.blocked_reason}", metadata=metadata,
            cause="test data", evidence={"request_sent": False, "request_validity": {"passed": False}},
        )
    try:
        create_request = _finalize_request(
            with_cookies(
                {"path": baseline.path, "query": baseline.query, "headers": baseline.headers, "body": baseline.body},
                baseline,
            ),
            run_id,
        )
        # Part 1 of the client-settable-id fix: G14 builds its create
        # request directly (never via a named fixture), so it needs the
        # exact same generated-id injection FixtureBuilder gives every other
        # create -- otherwise a client-settable id stays exactly as
        # ambiguous/unreliable here as it was before the fix.
        create_request, generated = inject_generated_id(resources, create_operation.operation_id, create_request)
    except BindingError as exc:
        return _special_blocked(test_def, "G14", f"could not build lifecycle create request: {exc}", metadata, sensitive_fields)
    responses: list[tuple[str, Response]] = []
    resource_id: Any = None
    deleted = False
    status, reason = "Fail", None
    fail_cause: Optional[str] = None
    cleanup_failed = False
    transport_error: Optional[str] = None
    ledger_ref = new_ref()

    def _ledger(event: str, **fields: Any) -> None:
        journal_event(
            event, ref=ledger_ref, resource_name=resource_name, resource_id=resource_id,
            operation_id=fields.pop("operation_id", delete_operation.operation_id), **fields,
        )

    def _journal_absent(read_response: Response) -> None:
        if read_response.status == resource.lifecycle.not_found_status:
            _ledger("absent_verified", operation_id=read_operation.operation_id, status=read_response.status)
        elif 200 <= read_response.status < 300:
            _ledger(
                "still_readable", operation_id=read_operation.operation_id, status=read_response.status,
                reason=f"read after delete returned HTTP {read_response.status}",
            )

    def _request_for(operation: Operation, definition: Any, identifier: Any) -> dict[str, Any]:
        step_baseline = build_baseline(operation, qa_data, resources)
        return _finalize_request(with_cookies({
            "path": {**step_baseline.path, **_substitute_id(definition.path, identifier)},
            "query": {**step_baseline.query, **_substitute_id(definition.query, identifier)},
            "headers": dict(step_baseline.headers),
            "body": merge_body(step_baseline.body, _substitute_id(definition.body, identifier)),
        }, step_baseline), run_id)

    try:
        create_response = execute(transport, create_operation, create_request, extra_headers=extra_headers)
        responses.append(("create", create_response))
        if not (200 <= create_response.status < 300):
            reason = f"create returned HTTP {create_response.status}"
            fail_cause = "needs review"  # the generated create body may simply be invalid
        else:
            resource_id_known = False
            if resource_name in generated:
                # Govi Testing Engine chose this id itself; no response read-back needed or
                # trusted -- see inject_generated_id.
                resource_id = generated[resource_name]
                resource_id_known = True
            else:
                try:
                    resource_id = extract_json_path(create_response.body, resource.id)
                except BindingError as exc:
                    reason = f"create response did not provide resource id {resource.id!r}: {exc}"
                    fail_cause = "needs review"
                    journal_event(
                        "created", ref=ledger_ref, operation_id=create_operation.operation_id,
                        resource_name=resource_name, resource_id=None, reason=str(exc),
                    )
                else:
                    resource_id_known = True
            if resource_id_known:
                _ledger("created", operation_id=create_operation.operation_id)
                read_request = _request_for(read_operation, resource.read, resource_id)
                read_response = execute(transport, read_operation, read_request, extra_headers=extra_headers)
                responses.append(("read", read_response))
                if not (200 <= read_response.status < 300):
                    reason = f"read after create returned HTTP {read_response.status}"
                else:
                    update_def = resource.lifecycle.update
                    if update_def is not None:
                        update_operation = contract.get(update_def.operation)
                        update_request = _request_for(update_operation, update_def, resource_id)
                        update_response = execute(transport, update_operation, update_request, extra_headers=extra_headers)
                        responses.append(("update", update_response))
                        update_check, update_error = safe_check(check_expectation, update_def.expect, update_response)
                        if update_error:
                            status, reason, fail_cause = "EngineError", update_error, "engine"
                        elif not update_check.passed:
                            reason = f"update: {update_check.reason}"
                        else:
                            updated_response = execute(transport, read_operation, read_request, extra_headers=extra_headers)
                            responses.append(("read_after_update", updated_response))
                            final_check, final_error = safe_check(
                                check_expectation, resource.lifecycle.final_expect, updated_response
                            )
                            if final_error:
                                status, reason, fail_cause = "EngineError", final_error, "engine"
                            elif not final_check.passed:
                                reason = f"read after update: {final_check.reason}"

                    if reason is None:
                        delete_request = _request_for(delete_operation, resource.cleanup, resource_id)
                        _ledger("cleanup_attempted")
                        delete_response = execute(transport, delete_operation, delete_request, extra_headers=extra_headers)
                        responses.append(("delete", delete_response))
                        deleted = 200 <= delete_response.status < 300
                        if not deleted:
                            reason = f"delete returned HTTP {delete_response.status}"
                            _ledger("cleanup_failed", status=delete_response.status, reason=reason)
                        else:
                            _ledger("cleanup_succeeded", status=delete_response.status)
                            absent_response = execute(transport, read_operation, read_request, extra_headers=extra_headers)
                            responses.append(("read_after_delete", absent_response))
                            _journal_absent(absent_response)
                            expected = resource.lifecycle.not_found_status
                            if absent_response.status != expected:
                                reason = (
                                    f"read after delete returned HTTP {absent_response.status}, expected {expected}; "
                                    "the resource remains observable after deletion"
                                )
                            else:
                                status, reason = "Pass", None
    except (TransportError, BindingError) as exc:
        status, reason = "Blocked", str(exc)
        if isinstance(exc, TransportError):
            transport_error, fail_cause = str(exc), "environment"
        else:
            fail_cause = "test data"
    finally:
        if resource_id is not None and not deleted:
            try:
                cleanup_request = _request_for(delete_operation, resource.cleanup, resource_id)
                _ledger("cleanup_attempted")
                cleanup_response = execute(transport, delete_operation, cleanup_request, extra_headers=extra_headers)
                responses.append(("cleanup", cleanup_response))
                if not (200 <= cleanup_response.status < 300):
                    cleanup_error = f"cleanup {delete_operation.operation_id} returned HTTP {cleanup_response.status}"
                    _ledger("cleanup_failed", status=cleanup_response.status, reason=cleanup_error)
                    cleanup_failed = True
                    reason = "; ".join(part for part in (reason, cleanup_error) if part)
                    if status == "Pass":
                        status = "Fail"
                else:
                    deleted = True
                    _ledger("cleanup_succeeded", status=cleanup_response.status)
                    cleanup_read = execute(
                        transport, read_operation, _request_for(read_operation, resource.read, resource_id),
                        extra_headers=extra_headers,
                    )
                    responses.append(("read_after_cleanup", cleanup_read))
                    _journal_absent(cleanup_read)
                    if cleanup_read.status != resource.lifecycle.not_found_status:
                        cleanup_error = (
                            f"cleanup left {resource_name}={resource_id} readable: HTTP {cleanup_read.status}, "
                            f"expected {resource.lifecycle.not_found_status}"
                        )
                        cleanup_failed = True
                        reason = "; ".join(part for part in (reason, cleanup_error) if part)
                        status = "Fail"
            except (TransportError, BindingError) as exc:
                cleanup_failed = True
                cleanup_error = f"cleanup {delete_operation.operation_id} failed: {exc}"
                _ledger("cleanup_failed", reason=cleanup_error)
                reason = "; ".join(part for part in (reason, cleanup_error) if part)
                if status == "Pass":
                    status = "Fail"

    last_response = responses[-1][1] if responses else None
    metadata["steps"] = [
        {"name": name, "status": response.status,
         "headers": redact_response_headers(response.headers, sensitive_fields),
         "body": redact_response_body(response.body, sensitive_fields)}
        for name, response in responses
    ]
    return TestResult(
        test_id=test_def["test_id"], operation_id=test_def["operation_id"], rule="G14",
        status=status, expected_status=resource.lifecycle.not_found_status,
        actual_status=last_response.status if last_response else None,
        elapsed_ms=last_response.elapsed_ms if last_response else None,
        request=redact_request(create_request, sensitive_fields),
        response=(
            {"status": last_response.status, "headers": redact_response_headers(last_response.headers, sensitive_fields),
             "body": redact_response_body(last_response.body, sensitive_fields)}
            if last_response is not None else None
        ),
        error=reason, metadata=metadata,
        cause=(
            "cleanup" if cleanup_failed else
            fail_cause if status != "Pass" and fail_cause else
            "API behavior" if status == "Fail" else None
        ),
        evidence={
            "request_sent": bool(responses),
            "response_received": bool(responses),
            "transport": {"passed": transport_error is None, "error": transport_error},
            "cleanup": {"passed": (resource_id is None or deleted) and not cleanup_failed, "direct_state_verified": any(name in {"read_after_delete", "read_after_cleanup"} for name, _ in responses)},
            "timeline": [{"name": name, "status": response.status} for name, response in responses],
        },
    )


def _run_pagination_case(
    test_def: dict[str, Any], contract: ContractModel, resources: ResourcesConfig,
    qa_data: QAData, transport: Transport, sensitive_fields: list[str],
    extra_headers: Optional[dict[str, str]], run_id: str = "",
) -> TestResult:
    """G15: adjacent pages must be bounded and must not repeat an item."""
    metadata = dict(test_def.get("metadata", {}))
    definition = PaginationDef.model_validate(metadata["pagination"])
    operation = contract.get(definition.operation)
    metadata["module"] = operation.tags[0] if operation.tags else ""
    metadata["endpoint"] = f"{operation.method} {operation.path}"
    baseline = build_baseline(operation, qa_data, resources)
    if baseline.blocked:
        return TestResult(test_def["test_id"], test_def["operation_id"], "G15", "Blocked", None, None, None,
                          {}, None, f"could not build pagination request: {baseline.blocked_reason}", metadata,
                          cause="test data", evidence={"request_sent": False, "request_validity": {"passed": False}})

    requests: list[dict[str, Any]] = []
    responses: list[Response] = []
    try:
        for page in (definition.first_page, definition.first_page + 1):
            query = {**baseline.query, definition.page_parameter: page}
            if definition.page_size_parameter:
                query[definition.page_size_parameter] = definition.page_size
            request = _finalize_request(
                with_cookies(
                    {"path": baseline.path, "query": query, "headers": baseline.headers, "body": baseline.body},
                    baseline,
                ),
                run_id,
            )
            requests.append(request)
            responses.append(execute(transport, operation, request, extra_headers=extra_headers))
    except BindingError as exc:
        return _special_blocked(test_def, "G15", f"could not build pagination request: {exc}", metadata, sensitive_fields)
    except TransportError as exc:
        return TestResult(test_def["test_id"], test_def["operation_id"], "G15", "Blocked", None, None, None,
                          redact_request(requests[-1] if requests else {}, sensitive_fields), None, str(exc), metadata,
                          cause="environment",
                          evidence={"request_sent": True, "response_received": bool(responses),
                                    "transport": {"passed": False, "error": str(exc)}})

    reason: Optional[str] = None
    fail_cause = "API behavior"
    if any(not 200 <= response.status < 300 for response in responses):
        reason = "pagination requests returned " + ", ".join(str(response.status) for response in responses)
        fail_cause = "needs review"  # a non-2xx page may be bad generated input rather than a defect
    else:
        try:
            pages = [extract_json_path(response.body, definition.items_path) for response in responses]
            if any(not isinstance(items, list) for items in pages):
                reason = f"items_path {definition.items_path!r} did not resolve to an array on every page"
                fail_cause = "contract mismatch"
            elif definition.page_size_parameter and any(len(items) > definition.page_size for items in pages):
                reason = f"a page contained more than configured page_size {definition.page_size}"
            else:
                ids = [
                    {json.dumps(extract_json_path(item, definition.item_id_path), sort_keys=True) for item in items}
                    for items in pages
                ]
                overlap = ids[0] & ids[1]
                if overlap:
                    reason = f"adjacent pages repeat item identifier(s): {sorted(overlap)}"
        except BindingError as exc:
            reason = str(exc)
            fail_cause = "contract mismatch"

    metadata["pages"] = [
        {"page": definition.first_page + index, "status": response.status,
         "headers": redact_response_headers(response.headers, sensitive_fields),
         "body": redact_response_body(response.body, sensitive_fields)}
        for index, response in enumerate(responses)
    ]
    last = responses[-1]
    return TestResult(
        test_def["test_id"], test_def["operation_id"], "G15", "Pass" if reason is None else "Fail",
        None, last.status, last.elapsed_ms, redact_request(requests[-1], sensitive_fields),
        {"status": last.status, "headers": redact_response_headers(last.headers, sensitive_fields),
         "body": redact_response_body(last.body, sensitive_fields)}, reason, metadata,
        cause=None if reason is None else fail_cause,
        evidence={
            "request_sent": True, "response_received": True,
            "transport": {"passed": True, "error": None},
            "page_statuses": [r.status for r in responses],
        },
    )


def _run_async_job_case(
    test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id: str = ""
) -> TestResult:
    """G16: an accepted job is not a pass until its configured terminal state succeeds."""
    metadata = dict(test_def.get("metadata", {}))
    definition = AsyncJobDef.model_validate(metadata["async_job"])
    start = contract.get(definition.start_operation)
    poll = contract.get(definition.poll.operation)
    baseline = build_baseline(start, qa_data, resources)
    if baseline.blocked:
        return TestResult(test_def["test_id"], test_def["operation_id"], "G16", "Blocked", None, None, None, {}, None,
                          f"could not build job start request: {baseline.blocked_reason}", metadata,
                          cause="test data", evidence={"request_sent": False, "request_validity": {"passed": False}})
    responses: list[Response] = []
    # A job-start operation can itself be a configured resource's creator; a
    # resource it makes is cleaned up like any other test's own creation.
    ledger = ResourceLedger()
    creation_errors: list[str] = []
    # The start operation's own path/query/body can carry a resources.yaml
    # `bind` placeholder (e.g. a job started against an already-existing
    # widget: POST /widgets/{widget_id}/export) exactly like any other
    # operation's baseline -- resolve it through the SAME FixtureBuilder
    # idempotency/cross_tenant already use, not a raw build-and-send, so
    # that placeholder is actually built into a real resource instead of
    # reaching the wire unresolved (see _finalize_request's own guard).
    fixture_builder = FixtureBuilder(transport, contract, resources, qa_data, ledger, headers=extra_headers, run_id=run_id)
    try:
        start_request = fixture_builder.resolve_request(
            with_cookies(
                {"path": baseline.path, "query": baseline.query, "headers": baseline.headers, "body": baseline.body},
                baseline,
            )
        )
        start_request = _finalize_request(start_request, run_id)
        # Part 1 of the client-settable-id fix: the job-start operation can
        # itself be a configured resource's creator.
        start_request, generated_ids = inject_generated_id(resources, start.operation_id, start_request)
    except (BindingError, TransportError) as exc:
        cleanup_errors = _drain_ledger(ledger, resources, contract, transport, extra_headers)
        reason = f"could not build job start request: {exc}"
        if cleanup_errors:
            reason = "; ".join([reason] + cleanup_errors)
        return _special_blocked(test_def, "G16", reason, metadata, sensitive_fields)
    fail_cause: Optional[str] = "API behavior"
    transport_error: Optional[str] = None
    try:
        started = execute(transport, start, start_request, extra_headers=extra_headers)
        responses.append(started)
        creation_errors.extend(_record_own_creation(ledger, started, start, resources, generated_ids))
        if not 200 <= started.status < 300:
            reason = f"job start returned HTTP {started.status}"
            fail_cause = "needs review"  # the generated start request may be what the API rejected
        else:
            job_id = extract_json_path(started.body, definition.job_id_path)
            poll_base = build_baseline(poll, qa_data, resources)
            poll_request = _finalize_request(with_cookies({
                "path": {**poll_base.path, **_substitute_id(definition.poll.path, job_id)},
                "query": {**poll_base.query, **_substitute_id(definition.poll.query, job_id)},
                "headers": poll_base.headers,
                "body": merge_body(poll_base.body, _substitute_id(definition.poll.body, job_id)),
            }, poll_base), run_id)
            reason = f"job did not reach a terminal state after {definition.max_attempts} poll attempt(s)"
            for attempt in range(definition.max_attempts):
                response = execute(transport, poll, poll_request, extra_headers=extra_headers)
                responses.append(response)
                if not 200 <= response.status < 300:
                    reason = f"job poll returned HTTP {response.status}"
                    break
                state = extract_json_path(response.body, definition.status_path)
                if state in definition.success_statuses:
                    reason = None
                    break
                if state in definition.failure_statuses:
                    reason = f"job reached failure state {state!r}"
                    break
                if attempt < definition.max_attempts - 1 and definition.poll_interval_ms:
                    time.sleep(definition.poll_interval_ms / 1000)
    except (BindingError, TransportError) as exc:
        reason = str(exc)
        if isinstance(exc, TransportError):
            transport_error, fail_cause = reason, "environment"
        else:
            fail_cause = "contract mismatch"  # job_id_path / status_path did not match the response
    finally:
        cleanup_errors = creation_errors + _drain_ledger(ledger, resources, contract, transport, extra_headers)
    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
    last = responses[-1] if responses else None
    metadata["polls"] = [
        {"status": r.status, "headers": redact_response_headers(r.headers, sensitive_fields),
         "body": redact_response_body(r.body, sensitive_fields)}
        for r in responses
    ]
    return TestResult(test_def["test_id"], test_def["operation_id"], "G16", "Pass" if reason is None else "Fail", None,
                      last.status if last else None, last.elapsed_ms if last else None,
                      redact_request(start_request, sensitive_fields),
                      ({"status": last.status, "headers": redact_response_headers(last.headers, sensitive_fields),
                        "body": redact_response_body(last.body, sensitive_fields)} if last else None), reason, metadata,
                      cause="cleanup" if cleanup_errors else (fail_cause if reason else None),
                      evidence={"request_sent": bool(responses) or transport_error is not None,
                                "response_received": bool(responses),
                                "transport": {"passed": transport_error is None, "error": transport_error},
                                "poll_statuses": [r.status for r in responses],
                                "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors}})


# Retry-After is honoured before a retry, but never for longer than this: a
# hostile or misconfigured value must not stall the run.
_MAX_RETRY_AFTER_SECONDS = 10.0


def _retry_after_seconds(headers: dict[str, str], name: str) -> float:
    for key, value in headers.items():
        if key.lower() == name.lower():
            try:
                return min(max(float(str(value).strip()), 0.0), _MAX_RETRY_AFTER_SECONDS)
            except ValueError:
                return 0.0  # an HTTP-date form: presence was already verified
    return 0.0


def _run_rate_limit_case(
    test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id: str = ""
) -> TestResult:
    metadata = dict(test_def.get("metadata", {}))
    rule = RateLimitDef.model_validate(metadata["rate_limit"])
    operation = contract.get(rule.operation)
    base = build_baseline(operation, qa_data, resources)
    try:
        request = _finalize_request(with_cookies({
            "path": {**base.path, **rule.path}, "query": {**base.query, **rule.query},
            "headers": {**base.headers, **rule.headers}, "body": merge_body(base.body, rule.body),
        }, base), run_id)
        # Part 1 of the client-settable-id fix: generated ONCE, then the
        # same request (including the generated id) is resent on every probe
        # and retry -- the point of a rate-limit check is resending the
        # identical call, same as G8 idempotency.
        request, generated_ids = inject_generated_id(resources, operation.operation_id, request)
    except BindingError as exc:
        return _special_blocked(test_def, "G17", f"could not build rate-limit request: {exc}", metadata, sensitive_fields)
    responses: list[Response] = []
    ledger = ResourceLedger()
    creation_errors: list[str] = []
    transport_error: Optional[str] = None
    try:
        first = execute(transport, operation, request, extra_headers=extra_headers)
        responses.append(first)
        creation_errors.extend(_record_own_creation(ledger, first, operation, resources, generated_ids))
        if first.status != rule.expected_status:
            reason = f"rate-limit probe returned HTTP {first.status}, expected {rule.expected_status}"
        elif not any(k.lower() == rule.retry_after_header.lower() for k in first.headers):
            reason = f"{rule.expected_status} response omitted {rule.retry_after_header}"
        else:
            reason = None
            wait = _retry_after_seconds(first.headers, rule.retry_after_header)
            for _ in range(rule.retry_attempts):
                if wait:
                    time.sleep(wait)  # retrying before the server's own guidance is not a valid recovery test
                r = execute(transport, operation, request, extra_headers=extra_headers)
                responses.append(r)
                creation_errors.extend(_record_own_creation(ledger, r, operation, resources, generated_ids))
                if r.status not in rule.retry_statuses:
                    reason = f"retry returned HTTP {r.status}, expected one of {rule.retry_statuses}"
                    break
    except TransportError as exc:
        reason = transport_error = str(exc)
    finally:
        cleanup_errors = creation_errors + _drain_ledger(ledger, resources, contract, transport, extra_headers)
    if cleanup_errors:
        reason = "; ".join(([reason] if reason else []) + cleanup_errors)
    last = responses[-1] if responses else None
    return TestResult(
        test_def["test_id"], test_def["operation_id"], "G17", "Pass" if reason is None else "Fail", rule.expected_status,
        last.status if last else None, last.elapsed_ms if last else None, redact_request(request, sensitive_fields),
        ({"status": last.status, "headers": redact_response_headers(last.headers, sensitive_fields),
          "body": redact_response_body(last.body, sensitive_fields)} if last else None),
        reason, metadata,
        cause="cleanup" if cleanup_errors else (
            ("environment" if transport_error else "API behavior") if reason else None
        ),
        evidence={
            "request_sent": bool(responses) or transport_error is not None,
            "response_received": bool(responses),
            "transport": {"passed": transport_error is None, "error": transport_error},
            "attempt_statuses": [r.status for r in responses],
            "cleanup": {"passed": not cleanup_errors, "errors": cleanup_errors},
        },
    )


_MUTATING_PROBE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _run_method_enforcement_case(
    test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id: str = ""
) -> TestResult:
    metadata = dict(test_def.get("metadata", {}))
    rule = MethodEnforcementDef.model_validate(metadata["method_enforcement"])
    operation = contract.get(rule.operation)
    baseline = build_baseline(operation, qa_data, resources)
    request = with_cookies({
        "path": {**baseline.path, **rule.path},
        "query": {**baseline.query, **rule.query},
        "headers": {**baseline.headers, **rule.headers},
        # The baseline can be blocked solely because an ordinary generated
        # test lacks a fixture-backed path parameter. Explicit `path` values
        # above may satisfy it, and G20 never sends the baseline body.
        # That keeps this independent check both usable and non-mutating.
        "body": None,
    }, baseline)
    request["headers"] = {**(extra_headers or {}), **request["headers"]}
    try:
        request = _finalize_request(request, run_id)
        unpinned = [p.name for p in operation.path_parameters if p.name not in rule.path]
        if rule.method in _MUTATING_PROBE_METHODS and unpinned:
            # A mutating verb aimed at an id the baseline made up (or a
            # fixture placeholder) is not "stateless"; the author must name
            # the exact throwaway id it is allowed to hit.
            raise BindingError(
                f"{rule.method} probe would target path parameter(s) {unpinned} that G20's `path` does not pin; "
                "set them explicitly to a throwaway id"
            )
        response = transport.send(rule.method, render_path(operation.path, request["path"]),
                                  headers=merge_cookies(request["headers"], request.get("cookies")),
                                  query=request["query"])
        reason = None if response.status == rule.expected_status else (
            f"undeclared {rule.method} returned HTTP {response.status}, expected {rule.expected_status}"
        )
    except BindingError as exc:
        return _special_blocked(test_def, "G20", str(exc), metadata, sensitive_fields, request)
    except (KeyError, TransportError) as exc:
        response = None
        reason = str(exc)
        transport_error = reason if isinstance(exc, TransportError) else None
    else:
        transport_error = None
    return TestResult(
        test_def["test_id"], test_def["operation_id"], "G20", "Pass" if reason is None else "Fail",
        rule.expected_status, response.status if response else None, response.elapsed_ms if response else None,
        redact_request(request, sensitive_fields),
        ({"status": response.status, "headers": redact_response_headers(response.headers, sensitive_fields),
          "body": redact_response_body(response.body, sensitive_fields)} if response else None),
        reason, metadata,
        cause=None if reason is None else ("environment" if transport_error else (
            "API behavior" if response is not None else "test data")),
        evidence={
            "request_sent": response is not None or transport_error is not None,
            "response_received": response is not None,
            "transport": {"passed": transport_error is None, "error": transport_error},
        },
    )


def _run_collection_case(
    test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id: str = ""
) -> TestResult:
    metadata = dict(test_def.get("metadata", {}))
    rule = CollectionInvariantDef.model_validate(metadata["collection"])
    op = contract.get(rule.operation)
    base = build_baseline(op, qa_data, resources)
    try:
        request = _finalize_request(
            with_cookies(
                {"path": base.path, "query": {**base.query, **rule.query}, "headers": base.headers, "body": base.body},
                base,
            ),
            run_id,
        )
    except BindingError as exc:
        return _special_blocked(test_def, "G18", f"could not build collection request: {exc}", metadata, sensitive_fields)
    responses: list[Response] = []
    reason: Optional[str] = None
    fail_cause = "API behavior"
    transport_error: Optional[str] = None
    try:
        responses = [execute(transport, op, request, extra_headers=extra_headers) for _ in range(2)]
        pages = (
            [extract_json_path(r.body, rule.items_path) for r in responses]
            if all(r.status // 100 == 2 for r in responses) else []
        )
        if len(pages) != 2 or any(not isinstance(p, list) for p in pages):
            reason = "collection query did not return two successful item arrays"
            fail_cause = "needs review"
        else:
            if rule.filter_field_path and any(
                extract_json_path(x, rule.filter_field_path) != rule.filter_value for x in pages[0]
            ):
                reason = "returned item violates configured filter"
            if reason is None and rule.sort_field_path:
                values = [extract_json_path(x, rule.sort_field_path) for x in pages[0]]
                try:
                    ordered = sorted(values, reverse=rule.sort_direction == "desc")
                except TypeError:
                    reason = "sort field values are not mutually comparable (mixed types or nulls)"
                else:
                    if values != ordered:
                        reason = "returned items violate configured sort order"
            if reason is None and (
                [extract_json_path(x, rule.item_id_path) for x in pages[0]]
                != [extract_json_path(x, rule.item_id_path) for x in pages[1]]
            ):
                reason = "repeated collection query was unstable"
    except (BindingError, TransportError) as exc:
        reason = str(exc)
        if isinstance(exc, TransportError):
            transport_error, fail_cause = reason, "environment"
        else:
            fail_cause = "contract mismatch"  # an items/id/sort path did not resolve in the response
    last = responses[-1] if responses else None
    return TestResult(
        test_def["test_id"], test_def["operation_id"], "G18", "Pass" if reason is None else "Fail", None,
        last.status if last else None, last.elapsed_ms if last else None, redact_request(request, sensitive_fields),
        ({"status": last.status, "headers": redact_response_headers(last.headers, sensitive_fields),
          "body": redact_response_body(last.body, sensitive_fields)} if last else None),
        reason, metadata,
        cause=None if reason is None else fail_cause,
        evidence={
            "request_sent": bool(responses) or transport_error is not None,
            "response_received": bool(responses),
            "transport": {"passed": transport_error is None, "error": transport_error},
            "statuses": [r.status for r in responses],
        },
    )


def _run_transition_case(
    test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id: str = ""
) -> TestResult:
    metadata = dict(test_def.get("metadata", {}))
    definition = resources.transitions[metadata["index"]]
    resource = resources.resources[definition.resource]
    assert resource.read is not None
    create_operation = contract.get(resource.created_by[0])
    create_base = build_baseline(create_operation, qa_data, resources)
    if create_base.blocked:
        return TestResult(
            test_def["test_id"], test_def["operation_id"], "G19", "Blocked",
            None, None, None, {}, None,
            f"could not build transition create request: {create_base.blocked_reason}", metadata,
            cause="test data", evidence={"request_sent": False, "request_validity": {"passed": False}},
        )
    try:
        create_request = _finalize_request(with_cookies({
            "path": create_base.path,
            "query": create_base.query,
            "headers": create_base.headers,
            "body": create_base.body,
        }, create_base), run_id)
        # Part 1 of the client-settable-id fix: G19 builds its create
        # request directly too (same reasoning as G14 above it).
        create_request, generated = inject_generated_id(resources, create_operation.operation_id, create_request)
    except BindingError as exc:
        return _special_blocked(
            test_def, "G19", f"could not build transition create request: {exc}", metadata, sensitive_fields
        )
    responses: list[tuple[str, Response]] = []
    resource_id = None
    cleaned = False
    cleanup_direct_state_verified = False
    reason: Optional[str] = None
    fail_cause: Optional[str] = None
    cleanup_failed = False
    transport_error: Optional[str] = None

    def request_for(operation: Operation, step, identifier) -> dict[str, Any]:
        base = build_baseline(operation, qa_data, resources)
        return _finalize_request(with_cookies({
            "path": {**base.path, **_substitute_id(step.path, identifier)},
            "query": {**base.query, **_substitute_id(step.query, identifier)},
            "headers": dict(base.headers),
            "body": merge_body(base.body, _substitute_id(step.body, identifier)),
        }, base), run_id)

    try:
        created = execute(transport, create_operation, create_request, extra_headers=extra_headers)
        responses.append(("create", created))
        if not 200 <= created.status < 300:
            reason = f"create returned HTTP {created.status}"
            fail_cause = "needs review"  # the generated create body may simply be invalid
        else:
            resource_id = (
                generated[definition.resource] if definition.resource in generated
                else extract_json_path(created.body, resource.id)
            )
            for index, step in enumerate(definition.setup):
                operation = contract.get(step.operation)
                response = execute(transport, operation, request_for(operation, step, resource_id), extra_headers=extra_headers)
                responses.append((f"setup_{index}", response))
                if not 200 <= response.status < 300:
                    reason = f"setup step {index} returned HTTP {response.status}"
                    fail_cause = "needs review"
                    break
            if reason is None:
                operation = contract.get(definition.allowed.operation)
                allowed = execute(transport, operation, request_for(operation, definition.allowed, resource_id), extra_headers=extra_headers)
                responses.append(("allowed", allowed))
                if not 200 <= allowed.status < 300:
                    reason = f"allowed transition returned HTTP {allowed.status}"
            if reason is None:
                operation = contract.get(definition.forbidden.operation)
                forbidden = execute(transport, operation, request_for(operation, definition.forbidden, resource_id), extra_headers=extra_headers)
                responses.append(("forbidden", forbidden))
                if forbidden.status != definition.forbidden_status:
                    reason = f"forbidden transition returned HTTP {forbidden.status}, expected {definition.forbidden_status}"
            if reason is None:
                read_operation = contract.get(resource.read.operation)
                read_response = execute(transport, read_operation, request_for(read_operation, resource.read, resource_id), extra_headers=extra_headers)
                responses.append(("final_read", read_response))
                check, engine_error = safe_check(check_expectation, definition.final_expect, read_response)
                if engine_error:
                    reason, fail_cause = engine_error, "engine"
                elif not check.passed:
                    reason = f"final state: {check.reason}"
    except (BindingError, TransportError) as exc:
        reason = str(exc)
        if isinstance(exc, TransportError):
            transport_error, fail_cause = reason, "environment"
        else:
            fail_cause = "contract mismatch"  # the create response did not expose the resource id
    finally:
        if resource_id is not None:
            cleanup_operation = contract.get(resource.cleanup.operation)
            try:
                cleanup_response = execute(
                    transport,
                    cleanup_operation,
                    request_for(cleanup_operation, resource.cleanup, resource_id),
                    extra_headers=extra_headers,
                )
                responses.append(("cleanup", cleanup_response))
                cleaned = 200 <= cleanup_response.status < 300
                cleanup_error = None if cleaned else f"cleanup returned HTTP {cleanup_response.status}"
                cleanup_failed = not cleaned
                if cleaned:
                    read_operation = contract.get(resource.read.operation)
                    declared_absence = [
                        int(code) for code in read_operation.responses
                        if code.isdigit() and int(code) in {404, 410}
                    ]
                    if len(declared_absence) == 1:
                        cleanup_read = execute(
                            transport,
                            read_operation,
                            request_for(read_operation, resource.read, resource_id),
                            extra_headers=extra_headers,
                        )
                        responses.append(("read_after_cleanup", cleanup_read))
                        cleanup_direct_state_verified = cleanup_read.status == declared_absence[0]
                        if not cleanup_direct_state_verified:
                            cleanup_failed = True
                            cleanup_error = (
                                f"cleanup left {definition.resource}={resource_id} readable: "
                                f"HTTP {cleanup_read.status}, expected {declared_absence[0]}"
                            )
            except (TransportError, BindingError) as exc:
                cleanup_failed = True
                cleanup_error = f"cleanup failed: {exc}"
            if cleanup_error:
                reason = "; ".join(filter(None, [reason, cleanup_error]))

    metadata["steps"] = [
        {"name": name, "status": response.status,
         "headers": redact_response_headers(response.headers, sensitive_fields),
         "body": redact_response_body(response.body, sensitive_fields)}
        for name, response in responses
    ]
    metadata["cleanup_succeeded"] = cleaned
    last = responses[-1][1] if responses else None
    return TestResult(
        test_def["test_id"], test_def["operation_id"], "G19",
        "Pass" if reason is None else "Fail", None,
        last.status if last else None, last.elapsed_ms if last else None,
        redact_request(create_request, sensitive_fields),
        ({"status": last.status, "headers": redact_response_headers(last.headers, sensitive_fields),
          "body": redact_response_body(last.body, sensitive_fields)} if last else None),
        reason, metadata,
        cause=("cleanup" if cleanup_failed else (fail_cause or "API behavior") if reason else None),
        evidence={
            "request_sent": bool(responses) or transport_error is not None,
            "response_received": bool(responses),
            "transport": {"passed": transport_error is None, "error": transport_error},
            "first_failing_step": next(
                (index for index, step in enumerate(metadata["steps"]) if step["name"] not in {"cleanup", "read_after_cleanup"} and not 200 <= step["status"] < 300),
                None,
            ),
            "cleanup": {
                "passed": cleaned and (cleanup_direct_state_verified or not any(name == "read_after_cleanup" for name, _ in responses)),
                "direct_state_verified": cleanup_direct_state_verified,
            },
            "timeline": [{"name": name, "status": response.status} for name, response in responses],
        },
    )


def _dispatch_test(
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
) -> TestResult:
    metadata = test_def.get("metadata", {})
    if metadata.get("kind") == "workflow":
        return _run_workflow_case(
            test_def, contract, resources, qa_data, transport, run_id, sensitive_fields, extra_headers,
            error_envelope_schema=error_envelope_schema,
        )
    if metadata.get("kind") == "cross_tenant":
        return _run_cross_tenant_case(
            test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers,
            secondary_tenant_headers, run_id=run_id,
        )
    if metadata.get("kind") == "idempotency":
        return _run_idempotency_case(
            test_def, contract, resources, qa_data, transport, run_id, sensitive_fields, extra_headers,
            error_envelope_schema,
        )
    if metadata.get("kind") == "partial_failure":
        return _run_partial_failure_case(
            test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers,
            error_envelope_schema, run_id=run_id,
        )
    if metadata.get("kind") == "lifecycle":
        return _run_lifecycle_case(
            test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id=run_id,
        )
    if metadata.get("kind") == "pagination":
        return _run_pagination_case(
            test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id=run_id,
        )
    if metadata.get("kind") == "async_job":
        return _run_async_job_case(
            test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id=run_id,
        )
    if metadata.get("kind") == "rate_limit":
        return _run_rate_limit_case(test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id=run_id)
    if metadata.get("kind") == "method_enforcement":
        return _run_method_enforcement_case(test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id=run_id)
    if metadata.get("kind") == "collection_invariants":
        return _run_collection_case(test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id=run_id)
    if metadata.get("kind") == "transition":
        return _run_transition_case(test_def, contract, resources, qa_data, transport, sensitive_fields, extra_headers, run_id=run_id)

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
) -> TestResult:
    if test_def.get("blocked"):
        return _blocked_result(test_def, contract, sensitive_fields)

    recorder = _TrafficRecorder(transport, sensitive_fields, extra_headers, secondary_tenant_headers)
    try:
        result = _dispatch_test(
            test_def, contract, resources, qa_data, recorder, run_id, sensitive_fields, extra_headers,
            latency_thresholds_ms, error_envelope_schema, secondary_tenant_headers,
        )
    except RequestConstructionError as exc:
        # Any path (multi-step cases included): the engine could not build a
        # legal wire request. That is never an API defect.
        result = TestResult(
            test_id=test_def["test_id"], operation_id=test_def["operation_id"], rule=test_def["rule"],
            status="Blocked", expected_status=test_def.get("expected_status"), actual_status=None,
            elapsed_ms=None, request=redact_request(test_def.get("request") or {}, sensitive_fields),
            response=None,
            error=f"{test_def['operation_id']}: could not build a legal request: {exc}",
            metadata=dict(test_def.get("metadata") or {}), cause="request construction",
            evidence={"request_sent": False, "request_validity": {"passed": False, "errors": [str(exc)]}},
        )
    return _finish_result(result, recorder.secrets)
