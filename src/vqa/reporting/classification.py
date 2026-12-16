"""Root-cause classification for API-run results.

``classify_root_cause`` is the original, report-compatible three-bucket
classifier.  ``classify_failure`` is the newer, operator-facing layer: it
answers the first question a person triaging a run asks -- *is this the
product, this test's data, the Govi Testing Engine project configuration, the target
environment, or Govi Testing Engine itself?*  It intentionally preserves the older function
so existing Excel reports and project overrides keep their current meaning.

The new classification never promotes an untrusted generated request to an
API defect.  When Govi Testing Engine records ``needs review`` or ``test data``, the result is
reported as invalid test data until a user supplies a reviewed expectation.

Root-cause classification for Fail results -- direct answer to pilot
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

from dataclasses import dataclass
import re
from typing import Any, Optional

AUTH_CREDENTIAL = "auth/credential"
ENVIRONMENT_CONFIG = "environment/config"
APPLICATION_DEFECT = "application defect"

# Stable, user-facing categories for all non-success execution outcomes.
API_PRODUCT_DEFECT = "API/product defect"
INVALID_TEST_DATA = "invalid test data"
CONFIGURATION_ERROR = "configuration error"
TARGET_ENVIRONMENT_FAILURE = "target/environment failure"
VQA_ENGINE_ERROR = "Govi Testing Engine error"


@dataclass(frozen=True)
class FailureClassification:
    """A deterministic, actionable classification for one result.

    ``confidence`` describes the classifier's evidence, rather than the
    severity of the problem.  A runner-recorded cause is high confidence;
    status-only fallback is medium; an unreviewed generated request is low.
    """

    category: str
    confidence: str  # "high" | "medium" | "low"
    rationale: str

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


_RECORDED_CAUSES: dict[str, tuple[str, str, str]] = {
    "api behavior": (API_PRODUCT_DEFECT, "high", "Govi Testing Engine recorded an API behavior mismatch."),
    "contract mismatch": (API_PRODUCT_DEFECT, "high", "The target violated its declared API contract."),
    "test data": (INVALID_TEST_DATA, "high", "Govi Testing Engine recorded that the generated request was not valid for this target."),
    "needs review": (INVALID_TEST_DATA, "low", "The generated request is not yet a reviewed, valid test fixture."),
    "configuration": (CONFIGURATION_ERROR, "high", "Govi Testing Engine recorded a project or credential configuration error."),
    "request construction": (CONFIGURATION_ERROR, "high", "Govi Testing Engine could not construct the configured request."),
    "environment": (TARGET_ENVIRONMENT_FAILURE, "high", "The target could not be reached or was unavailable."),
    "cleanup": (TARGET_ENVIRONMENT_FAILURE, "high", "The target could not complete required test cleanup."),
    "engine": (VQA_ENGINE_ERROR, "high", "Govi Testing Engine recorded an internal engine error."),
}


def classify_failure(
    result: dict[str, Any],
    overrides: Optional[dict[str, dict[str, str]]] = None,
) -> Optional[FailureClassification]:
    """Classify a non-success result into one actionable operator bucket.

    A project's explicit override wins.  Otherwise, this function consumes
    the *recorded* execution cause before guessing from an HTTP status: a
    connection timeout, malformed local URL, and server-side 500 can all
    otherwise look alike.  For retained legacy rows with no cause, it falls
    back to the existing root-cause classifier without changing that
    classifier's public output.
    """
    status = result.get("status")
    if status in (None, "Pass", "Not Executed"):
        return None
    if status == "EngineError":
        return FailureClassification(VQA_ENGINE_ERROR, "high", "Govi Testing Engine could not complete its own execution or validation.")

    override = _matching_override(result, overrides)
    if override:
        category = _canonical_category(override)
        if category:
            return FailureClassification(category, "high", "Classified by the project's explicit failure-category override.")

    cause = result.get("cause")
    if isinstance(cause, str):
        classified = _RECORDED_CAUSES.get(cause.strip().lower())
        if classified:
            return FailureClassification(*classified)

    # Project overrides remain authoritative even when classifying a legacy
    # row. Map their established three report labels into the five actionable
    # categories, while preserving an explicit new-category value as-is.
    legacy_category = classify_root_cause(result, overrides)
    category = _canonical_category(legacy_category)
    if category:
        return FailureClassification(category, "medium", "Classified from the response or project override.")

    # A Blocked result without a runner cause is ordinarily a project setup
    # issue (for example a missing fixture).  This avoids calling it an API
    # defect merely because it has no HTTP response.
    if status == "Blocked":
        return FailureClassification(CONFIGURATION_ERROR, "medium", "The test was blocked before a conclusive target response.")
    return None


def _matching_override(
    result: dict[str, Any], overrides: Optional[dict[str, dict[str, str]]],
) -> Optional[str]:
    """Return the configured override without interpreting a recorded cause."""
    overrides = overrides or {}
    status = (result.get("response") or {}).get("status") or result.get("actual_status")
    if status is not None:
        override = overrides.get("status", {}).get(str(status))
        if override:
            return override
    error_code = _extract_error_code(result)
    return overrides.get("error_code", {}).get(error_code) if error_code else None


def _canonical_category(category: Optional[str]) -> Optional[str]:
    return {
        AUTH_CREDENTIAL: CONFIGURATION_ERROR,
        ENVIRONMENT_CONFIG: TARGET_ENVIRONMENT_FAILURE,
        APPLICATION_DEFECT: API_PRODUCT_DEFECT,
        API_PRODUCT_DEFECT: API_PRODUCT_DEFECT,
        INVALID_TEST_DATA: INVALID_TEST_DATA,
        CONFIGURATION_ERROR: CONFIGURATION_ERROR,
        TARGET_ENVIRONMENT_FAILURE: TARGET_ENVIRONMENT_FAILURE,
        VQA_ENGINE_ERROR: VQA_ENGINE_ERROR,
    }.get(category)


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

    # A project's explicit `failure_categories` is a reviewed decision, so it
    # outranks everything. It must be checked before the observed cause:
    # every new run records one, which would otherwise make it dead config.
    if status is not None:
        override = overrides.get("status", {}).get(str(status))
        if override:
            return override

    error_code = _extract_error_code(result)
    if error_code:
        override = overrides.get("error_code", {}).get(error_code)
        if override:
            return override

    # New Govi Testing Engine runs carry the observed cause from execution. Preserve the
    # legacy status heuristic only for older imported/retained bundles.
    observed = result.get("cause")
    if observed:
        return str(observed)

    if status in (401, 403):
        return AUTH_CREDENTIAL
    if isinstance(status, int) and status >= 500:
        if _expected_only_a_client_error(result):
            # This test sent input Govi Testing Engine built to be deliberately bad (a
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
    metadata = result.get("metadata") or {}
    if metadata.get("external_format") == "sarif":
        return {"error": "High", "warning": "Medium", "note": "Low", "none": "Low"}.get(
            metadata.get("severity"), "Medium"
        )
    if _looks_security_relevant(result):
        return "Critical" if category == AUTH_CREDENTIAL else "High"
    return _SEVERITY_BY_CATEGORY.get(category or "", "Medium")


def default_priority(result: dict[str, Any], category: Optional[str]) -> str:
    metadata = result.get("metadata") or {}
    if metadata.get("external_format") == "sarif":
        return "P1" if metadata.get("severity") == "error" else "P2"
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
