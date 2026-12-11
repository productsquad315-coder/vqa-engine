"""Root-cause classification for Fail results -- direct answer to pilot
feedback Part 2: "the report flattened three unrelated failure causes
(invalid JWT, app-not-registered, DynamoDB misconfiguration) into one
undifferentiated Fail bucket... [which] forced a manual reconstruction
after the fact." This assigns every Fail result one of three buckets:

  auth/credential   -- the caller's own credentials/token are the problem
  environment/config -- the SERVICE is broken/misconfigured, not the request
  application defect -- a real product bug worth a Bug Tracking row

A project can override the classification for specific statuses or body
error codes via qa.yaml's `failure_categories`; anything not covered falls
back to a status-code heuristic. Only Fail results are classified --
Pass/Blocked/Not Executed/EngineError all classify to None.
"""

from __future__ import annotations

import re
from typing import Any, Optional

AUTH_CREDENTIAL = "auth/credential"
ENVIRONMENT_CONFIG = "environment/config"
APPLICATION_DEFECT = "application defect"

_ERROR_CODE_KEYS = ("error_code", "code", "errorCode", "error")


def _extract_error_code(result: dict[str, Any]) -> Optional[str]:
    body = ((result.get("response") or {}).get("body")) or {}
    if not isinstance(body, dict):
        return None
    for key in _ERROR_CODE_KEYS:
        value = body.get(key)
        if isinstance(value, str):
            return value
    return None


def classify_root_cause(
    result: dict[str, Any],
    overrides: Optional[dict[str, dict[str, str]]] = None,
) -> Optional[str]:
    """`overrides` is {"status": {...}, "error_code": {...}} (the shape
    RootCauseOverrides.model_dump() produces)."""
    if result.get("status") != "Fail":
        return None

    status = (result.get("response") or {}).get("status") or result.get("actual_status")
    overrides = overrides or {}

    if status is not None:
        override = overrides.get("status", {}).get(str(status))
        if override:
            return override

    error_code = _extract_error_code(result)
    if error_code:
        override = overrides.get("error_code", {}).get(error_code)
        if override:
            return override

    if status in (401, 403):
        return AUTH_CREDENTIAL
    if isinstance(status, int) and status >= 500:
        if _expected_only_a_client_error(result):
            # This test sent input VQA built to be deliberately bad (a
            # missing field, a malformed body, a stripped auth header, ...)
            # and expected a clean rejection. A 5xx here means the app's own
            # input handling crashed instead of validating -- that is a
            # defect in the application, not the vaguer "service/environment
            # is broken" bucket a 5xx otherwise defaults to below (see the
            # module docstring's DynamoDB-misconfiguration example, which
            # genuinely was environmental and had no such expectation).
            return APPLICATION_DEFECT
        return ENVIRONMENT_CONFIG
    return APPLICATION_DEFECT


def _expected_only_a_client_error(result: dict[str, Any]) -> bool:
    expected = result.get("expected_status")
    if isinstance(expected, int):
        return 400 <= expected <= 499
    metadata = result.get("metadata") or {}
    status_range = (metadata.get("expect") or {}).get("status_range")
    if status_range:
        low, high = status_range
        return 400 <= low and high <= 499
    return False


_SEVERITY_BY_CATEGORY = {
    AUTH_CREDENTIAL: "High",
    ENVIRONMENT_CONFIG: "Medium",
    APPLICATION_DEFECT: "Medium",
}
_PRIORITY_BY_CATEGORY = {
    AUTH_CREDENTIAL: "P1",
    ENVIRONMENT_CONFIG: "P2",
    APPLICATION_DEFECT: "P2",
}

_SECURITY_KEYWORDS = ("auth", "isolation", "cross-tenant", "cross_tenant", "security", "permission")


def default_severity(result: dict[str, Any], category: Optional[str]) -> str:
    if _looks_security_relevant(result):
        return "Critical" if category == AUTH_CREDENTIAL else "High"
    return _SEVERITY_BY_CATEGORY.get(category or "", "Medium")


def default_priority(result: dict[str, Any], category: Optional[str]) -> str:
    if _looks_security_relevant(result):
        return "P1"
    return _PRIORITY_BY_CATEGORY.get(category or "", "P2")


def _looks_security_relevant(result: dict[str, Any]) -> bool:
    metadata = result.get("metadata") or {}
    haystack = " ".join(
        str(v)
        for v in (
            result.get("test_id", ""),
            metadata.get("case_name", ""),
            metadata.get("module", ""),
        )
    ).lower()
    return any(keyword in haystack for keyword in _SECURITY_KEYWORDS)


_ERROR_CODE_IN_REASON_RE = re.compile(r"'error_code':\s*'([^']+)'")
_MAX_BLOCKED_CAUSE_LEN = 140


def blocked_root_cause(result: dict[str, Any]) -> str:
    """A short, STABLE grouping key for a Blocked result's `error` reason,
    so downstream results blocked by the same underlying cause collapse
    into one Dashboard line instead of one line each. A raw reason string
    often embeds a per-request id/trace_id -- grouping on the raw string
    would treat every occurrence of the exact same cause as a different
    one, so this strips that volatile detail: if the reason contains a
    response body with an error_code, group on the reason's own prefix
    (before that body) plus the error_code; otherwise fall back to a
    length-capped prefix of the reason itself."""
    reason = (result.get("error") or "unknown reason").split(";")[0].strip()
    match = _ERROR_CODE_IN_REASON_RE.search(reason)
    if match:
        prefix = reason.split(" in ", 1)[0].strip() if " in " in reason else reason[:80]
        return f"{prefix} (error_code={match.group(1)})"
    return reason[:_MAX_BLOCKED_CAUSE_LEN]
