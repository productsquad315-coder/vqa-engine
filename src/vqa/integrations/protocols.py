"""Pure normalizers for protocol-specialist tool output.

The helpers in this module do not execute tools and do not depend on a
particular Pact, AsyncAPI, grpcurl, WebSocket, or SSE client.  They turn
already-parsed observations into dictionaries accepted by ``TestResult``.
Keeping this boundary data-only makes adapters version-pinnable and easy to
test without network access or optional protocol dependencies.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ..execution.redact import DEFAULT_SENSITIVE_FIELD_NAMES, DEFAULT_SENSITIVE_HEADERS, REDACTED


ADAPTER_SCHEMA_VERSION = 1
_MAX_TEXT = 4000
_MAX_ITEMS = 50
_PASS = {"pass", "passed", "ok", "success", "succeeded", "valid", "matched"}
_FAIL = {"fail", "failed", "failure", "invalid", "mismatch", "mismatched"}
_SKIP = {"skip", "skipped", "pending", "not_executed", "not executed", "ignored"}
_TIMEOUT = {"timeout", "timed_out", "timed out", "timedout"}
_ERROR = {"error", "errored", "broken", "tool_error", "tool error", "interrupted"}
_UNSUPPORTED = {"unsupported", "unsupported_version", "unsupported version"}


def _slug(value: Any) -> str:
    text = re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")
    return text or "unnamed"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def _tool_version(payload: Mapping[str, Any]) -> Any:
    return payload.get("version") or payload.get("schema_version") or payload.get("tool_version")


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT] + "...<truncated>"


def _secret_strings(secrets: Iterable[Any]) -> tuple[str, ...]:
    return tuple(sorted({str(value) for value in secrets if value is not None and len(str(value)) >= 4}, key=len, reverse=True))


def _safe(value: Any, *, secrets: tuple[str, ...], sensitive_fields: frozenset[str], depth: int = 0) -> Any:
    """Return bounded JSON-safe evidence with field- and value-based redaction."""
    if depth > 12:
        return "<maximum evidence depth reached>"
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(sorted(value.items(), key=lambda pair: str(pair[0]))):
            if index >= _MAX_ITEMS:
                result["<truncated>"] = f"{len(value) - _MAX_ITEMS} more field(s)"
                break
            name = str(key)
            result[name] = REDACTED if name.lower() in sensitive_fields else _safe(
                item, secrets=secrets, sensitive_fields=sensitive_fields, depth=depth + 1
            )
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        items = list(value)
        safe = [_safe(item, secrets=secrets, sensitive_fields=sensitive_fields, depth=depth + 1) for item in items[:_MAX_ITEMS]]
        if len(items) > _MAX_ITEMS:
            safe.append(f"<{len(items) - _MAX_ITEMS} more item(s)>")
        return safe
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        value = _text(value) or ""
        for secret in secrets:
            value = value.replace(secret, REDACTED)
        # Protect named secrets embedded in URLs, log fragments, or command
        # diagnostics even when the caller did not know their literal value.
        for name in sorted(sensitive_fields, key=len, reverse=True):
            value = re.sub(
                rf"(?i)(\b{re.escape(name)}\s*[=:]\s*)([^\s&;,]+)",
                rf"\1{REDACTED}",
                value,
            )
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _safe(str(value), secrets=secrets, sensitive_fields=sensitive_fields, depth=depth + 1)


def _status(raw: Any) -> tuple[str, str | None]:
    value = str(raw or "").strip().lower().replace("-", "_")
    if value in _PASS:
        return "Pass", None
    if value in _FAIL:
        return "Fail", "contract mismatch"
    if value in _SKIP:
        return "Not Executed", "not executed"
    if value in _TIMEOUT:
        return "EngineError", "timeout"
    if value in _UNSUPPORTED:
        return "Blocked", "unsupported version"
    if value in _ERROR or not value:
        return "EngineError", "tool error"
    return "EngineError", "tool error"


def _duration_ms(item: Mapping[str, Any]) -> float | None:
    value = item.get("elapsed_ms", item.get("duration_ms"))
    if value is None and item.get("duration") is not None:
        value = item["duration"]
        # JUnit-style duration values are conventionally seconds.
        if item.get("duration_unit", "seconds") in {"s", "sec", "second", "seconds"}:
            try:
                value = float(value) * 1000
            except (TypeError, ValueError):
                return None
    try:
        return max(0.0, float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def _message(item: Mapping[str, Any], fallback: str | None = None) -> str | None:
    for key in ("message", "error", "reason", "details", "failure"):
        value = item.get(key)
        if isinstance(value, Mapping):
            value = value.get("message") or value.get("detail") or value.get("type")
        if value:
            return _text(value)
    mismatches = item.get("mismatches") or item.get("violations") or item.get("errors")
    if isinstance(mismatches, Sequence) and not isinstance(mismatches, (str, bytes)) and mismatches:
        first = mismatches[0]
        if isinstance(first, Mapping):
            return _text(first.get("message") or first.get("description") or first.get("type"))
        return _text(first)
    return fallback


def _terminal_result(
    *, protocol: str, tool: str, version: Any, outcome: str, message: Any, secrets: tuple[str, ...],
    sensitive_fields: frozenset[str],
) -> list[dict[str, Any]]:
    status, cause = _status(outcome)
    item = {"outcome": outcome, "message": message, "version": version}
    return _finalize([(f"{tool}:{protocol}:adapter", item, status, cause, _text(message), None)],
                     protocol=protocol, tool=tool, version=version, secrets=secrets,
                     sensitive_fields=sensitive_fields)


def _prepare(
    payload: Mapping[str, Any], *, protocol: str, tool: str, supported_versions: Iterable[str] | None,
    secrets: Iterable[Any], sensitive_fields: Iterable[str],
) -> tuple[tuple[str, ...], frozenset[str], list[dict[str, Any]] | None]:
    if not isinstance(payload, Mapping):
        raise TypeError(f"{protocol} result must be a mapping")
    secret_values = _secret_strings(secrets)
    fields = frozenset(
        {name.lower() for name in (*DEFAULT_SENSITIVE_HEADERS, *DEFAULT_SENSITIVE_FIELD_NAMES, *sensitive_fields)}
    )
    version = _tool_version(payload)
    declared = {str(item) for item in supported_versions or ()}
    if payload.get("unsupported_version") or (declared and version is not None and str(version) not in declared):
        message = payload.get("message") or f"unsupported {tool} version: {version}"
        return secret_values, fields, _terminal_result(
            protocol=protocol, tool=tool, version=version, outcome="unsupported_version", message=message,
            secrets=secret_values, sensitive_fields=fields,
        )
    if payload.get("timed_out") or str(payload.get("status", "")).lower() in _TIMEOUT:
        message = payload.get("message") or payload.get("error") or f"{tool} timed out"
        return secret_values, fields, _terminal_result(
            protocol=protocol, tool=tool, version=version, outcome="timeout", message=message,
            secrets=secret_values, sensitive_fields=fields,
        )
    if payload.get("tool_error") is not None:
        message = payload.get("tool_error") or payload.get("message") or f"{tool} failed"
        return secret_values, fields, _terminal_result(
            protocol=protocol, tool=tool, version=version, outcome="tool_error", message=message,
            secrets=secret_values, sensitive_fields=fields,
        )
    return secret_values, fields, None


def _finalize(
    rows: list[tuple[str, Mapping[str, Any], str, str | None, str | None, float | None]], *,
    protocol: str, tool: str, version: Any, secrets: tuple[str, ...], sensitive_fields: frozenset[str],
) -> list[dict[str, Any]]:
    prepared = []
    for identity, item, status, cause, error, elapsed_ms in rows:
        native = item.get("outcome", item.get("status", item.get("result")))
        safe_item = _safe(item, secrets=secrets, sensitive_fields=sensitive_fields)
        # A test keeps its identity when only its outcome, duration, or
        # evidence changes between runs.  Canonical evidence is only the
        # deterministic tie-breaker for malformed reports with duplicate
        # natural identities.
        digest = hashlib.sha256(f"{protocol}\0{tool}\0{identity}".encode()).hexdigest()[:12]
        prepared.append((identity, digest, _canonical(safe_item), safe_item, status, cause, error, elapsed_ms, native))
    prepared.sort(key=lambda row: (row[0], row[2]))

    results: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for identity, digest, _canonical_item, safe_item, status, cause, error, elapsed_ms, native in prepared:
        seen[digest] = seen.get(digest, 0) + 1
        suffix = "" if seen[digest] == 1 else f".{seen[digest]}"
        safe_error = _safe(error, secrets=secrets, sensitive_fields=sensitive_fields) if error else None
        results.append({
            "test_id": f"external.{_slug(tool)}.{_slug(protocol)}.{digest}{suffix}",
            "operation_id": f"external:{tool}",
            "rule": "EXT",
            "status": status,
            "expected_status": None,
            "actual_status": None,
            "elapsed_ms": elapsed_ms,
            "request": {},
            "response": None,
            "error": safe_error,
            "metadata": {
                "kind": "external",
                "tool": tool,
                "api_protocol": protocol,
                "source": f"External protocol adapter: {tool}",
                "adapter": f"{protocol}-normalizer",
                "adapter_schema_version": ADAPTER_SCHEMA_VERSION,
                "tool_version": _safe(version, secrets=secrets, sensitive_fields=sensitive_fields),
                "native_outcome": _safe(native, secrets=secrets, sensitive_fields=sensitive_fields),
                "identity": _safe(identity, secrets=secrets, sensitive_fields=sensitive_fields),
            },
            "cause": cause,
            "evidence": {"observation": safe_item},
        })
    return results


def _junit_cases(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    suites = payload.get("testsuites") or payload.get("test_suites") or []
    if isinstance(suites, Mapping):
        suites = suites.get("testsuite") or suites.get("suites") or [suites]
    cases: list[Mapping[str, Any]] = []
    for suite in suites if isinstance(suites, Sequence) and not isinstance(suites, (str, bytes)) else []:
        if not isinstance(suite, Mapping):
            continue
        suite_name = suite.get("name") or "suite"
        raw_cases = suite.get("testcases") or suite.get("tests") or suite.get("cases") or []
        if isinstance(raw_cases, Mapping):
            raw_cases = raw_cases.get("testcase") or [raw_cases]
        for case in raw_cases if isinstance(raw_cases, Sequence) and not isinstance(raw_cases, (str, bytes)) else []:
            if isinstance(case, Mapping):
                merged = dict(case)
                merged.setdefault("suite", suite_name)
                cases.append(merged)
    return cases


def normalize_pact_results(
    payload: Mapping[str, Any], *, tool: str = "pact-verifier", supported_versions: Iterable[str] | None = None,
    secrets: Iterable[Any] = (), sensitive_fields: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Normalize Pact verifier JSON or a parsed JUnit-style result mapping."""
    secret_values, fields, terminal = _prepare(
        payload, protocol="pact", tool=tool, supported_versions=supported_versions,
        secrets=secrets, sensitive_fields=sensitive_fields,
    )
    if terminal is not None:
        return terminal
    items = payload.get("interactions") or payload.get("results")
    # JUnit reports mark only the cases that did NOT pass (failure / error /
    # skipped child); a passing case carries no verdict at all.
    junit_style = not items
    if junit_style:
        items = _junit_cases(payload)
    if isinstance(items, Mapping):
        items = items.get("interactions") or items.get("tests") or [items]
    rows = []
    for item in items if isinstance(items, Sequence) and not isinstance(items, (str, bytes)) else []:
        if not isinstance(item, Mapping):
            continue
        name = item.get("description") or item.get("name") or item.get("interaction") or "interaction"
        state = item.get("provider_state") or item.get("providerState") or item.get("suite") or ""
        raw = item.get("outcome", item.get("status", item.get("result")))
        if item.get("failure") or item.get("failures") or item.get("mismatches"):
            raw = "failed"
        elif item.get("error") or item.get("errors"):
            raw = "error"
        elif item.get("skipped"):
            raw = "skipped"
        elif junit_style and raw is None:
            raw = "passed"
        status, cause = _status(raw)
        rows.append((f"{state}:{name}", item, status, cause, _message(item, cause), _duration_ms(item)))
    return _finalize(rows, protocol="pact", tool=tool, version=_tool_version(payload),
                     secrets=secret_values, sensitive_fields=fields)


def normalize_asyncapi_results(
    payload: Mapping[str, Any], *, tool: str = "asyncapi-validator", supported_versions: Iterable[str] | None = None,
    secrets: Iterable[Any] = (), sensitive_fields: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Normalize channel/message validation outcomes from an AsyncAPI tool."""
    secret_values, fields, terminal = _prepare(
        payload, protocol="asyncapi", tool=tool, supported_versions=supported_versions,
        secrets=secrets, sensitive_fields=sensitive_fields,
    )
    if terminal is not None:
        return terminal
    items = payload.get("validations") or payload.get("messages") or payload.get("results") or []
    if isinstance(items, Mapping):
        items = [dict(value, channel=key) if isinstance(value, Mapping) else {"channel": key, "result": value}
                 for key, value in items.items()]
    rows = []
    for item in items if isinstance(items, Sequence) and not isinstance(items, (str, bytes)) else []:
        if not isinstance(item, Mapping):
            continue
        channel = item.get("channel") or item.get("topic") or "channel"
        message = item.get("message_name") or item.get("message") or item.get("name") or "message"
        operation = item.get("operation") or item.get("direction") or "observe"
        raw = item.get("outcome", item.get("status", item.get("result")))
        if raw is None and isinstance(item.get("valid"), bool):
            raw = "passed" if item["valid"] else "failed"
        status, cause = _status(raw)
        rows.append((f"{channel}:{operation}:{message}", item, status, cause, _message(item, cause), _duration_ms(item)))
    return _finalize(rows, protocol="asyncapi", tool=tool, version=_tool_version(payload),
                     secrets=secret_values, sensitive_fields=fields)


def normalize_grpc_results(
    payload: Mapping[str, Any], *, tool: str = "grpcurl", supported_versions: Iterable[str] | None = None,
    secrets: Iterable[Any] = (), sensitive_fields: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Normalize grpcurl/protobuf invocation and schema-check outcomes."""
    secret_values, fields, terminal = _prepare(
        payload, protocol="grpc", tool=tool, supported_versions=supported_versions,
        secrets=secrets, sensitive_fields=sensitive_fields,
    )
    if terminal is not None:
        return terminal
    items = payload.get("checks") or payload.get("calls") or payload.get("results") or []
    if isinstance(items, Mapping):
        items = [dict(value, method=key) if isinstance(value, Mapping) else {"method": key, "result": value}
                 for key, value in items.items()]
    rows = []
    for item in items if isinstance(items, Sequence) and not isinstance(items, (str, bytes)) else []:
        if not isinstance(item, Mapping):
            continue
        method = item.get("method") or item.get("rpc") or item.get("name") or "rpc"
        check = item.get("check") or item.get("kind") or "protobuf-contract"
        raw = item.get("outcome", item.get("status", item.get("result")))
        grpc_code = item.get("grpc_code", item.get("code"))
        if raw is None and grpc_code is not None:
            raw = "passed" if str(grpc_code).upper() in {"0", "OK"} else "failed"
        status, cause = _status(raw)
        rows.append((f"{method}:{check}", item, status, cause, _message(item, cause), _duration_ms(item)))
    return _finalize(rows, protocol="grpc", tool=tool, version=_tool_version(payload),
                     secrets=secret_values, sensitive_fields=fields)


def normalize_message_contract_results(
    payload: Mapping[str, Any], *, protocol: str, tool: str | None = None,
    supported_versions: Iterable[str] | None = None, secrets: Iterable[Any] = (),
    sensitive_fields: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Normalize WebSocket or SSE message-contract observations."""
    normalized_protocol = protocol.lower()
    if normalized_protocol not in {"websocket", "sse"}:
        raise ValueError("protocol must be 'websocket' or 'sse'")
    tool_name = tool or f"{normalized_protocol}-observer"
    secret_values, fields, terminal = _prepare(
        payload, protocol=normalized_protocol, tool=tool_name, supported_versions=supported_versions,
        secrets=secrets, sensitive_fields=sensitive_fields,
    )
    if terminal is not None:
        return terminal
    items = payload.get("observations") or payload.get("messages") or payload.get("results") or []
    if isinstance(items, Mapping):
        items = [dict(value, name=key) if isinstance(value, Mapping) else {"name": key, "result": value}
                 for key, value in items.items()]
    rows = []
    for item in items if isinstance(items, Sequence) and not isinstance(items, (str, bytes)) else []:
        if not isinstance(item, Mapping):
            continue
        stream = item.get("stream") or item.get("url") or item.get("channel") or "stream"
        event = item.get("event") or item.get("message_type") or item.get("name") or "message"
        sequence = item.get("sequence", item.get("index", ""))
        raw = item.get("outcome", item.get("status", item.get("result")))
        if raw is None and isinstance(item.get("valid"), bool):
            raw = "passed" if item["valid"] else "failed"
        status, cause = _status(raw)
        rows.append((f"{stream}:{event}:{sequence}", item, status, cause, _message(item, cause), _duration_ms(item)))
    return _finalize(rows, protocol=normalized_protocol, tool=tool_name, version=_tool_version(payload),
                     secrets=secret_values, sensitive_fields=fields)


__all__ = [
    "ADAPTER_SCHEMA_VERSION",
    "normalize_asyncapi_results",
    "normalize_grpc_results",
    "normalize_message_contract_results",
    "normalize_pact_results",
]
