"""Redacts secrets from a request/response BEFORE it is ever logged or
serialized to disk. Called at capture time (in the pytest plugin), never as
a later post-processing pass over already-written files.
"""

from __future__ import annotations

import copy
from typing import Any

REDACTED = "***REDACTED***"

# Always redacted, regardless of project config -- header names are matched
# case-insensitively, body field names are matched case-insensitively too.
DEFAULT_SENSITIVE_HEADERS = {"authorization", "x-api-key"}
DEFAULT_SENSITIVE_FIELD_NAMES = {"token", "api_key", "apikey", "password", "secret"}


def _matches(name: str, sensitive_names: set[str]) -> bool:
    return name.lower() in {s.lower() for s in sensitive_names}


def redact_headers(headers: dict[str, str], extra_sensitive: set[str]) -> dict[str, str]:
    sensitive = DEFAULT_SENSITIVE_HEADERS | extra_sensitive
    return {
        key: (REDACTED if _matches(key, sensitive) else value) for key, value in headers.items()
    }


def _redact_body(value: Any, extra_sensitive: set[str]) -> Any:
    sensitive = DEFAULT_SENSITIVE_FIELD_NAMES | extra_sensitive
    if isinstance(value, dict):
        return {
            key: (REDACTED if _matches(key, sensitive) else _redact_body(val, extra_sensitive))
            for key, val in value.items()
        }
    if isinstance(value, list):
        return [_redact_body(v, extra_sensitive) for v in value]
    return value


def redact_request(request: dict[str, Any], sensitive_fields: list[str]) -> dict[str, Any]:
    """`request` is {"path":..,"query":..,"headers":..,"body":..}; `sensitive_fields`
    is qa.yaml's extra list of header/body-field names to redact beyond the
    built-in defaults."""
    extra = set(sensitive_fields)
    out = copy.deepcopy(request)
    if "headers" in out:
        out["headers"] = redact_headers(out["headers"], extra)
    if "query" in out:
        out["query"] = _redact_body(out["query"], extra)
    if "path" in out:
        out["path"] = _redact_body(out["path"], extra)
    if "body" in out:
        out["body"] = _redact_body(out["body"], extra)
    return out


def redact_response_body(body: Any, sensitive_fields: list[str]) -> Any:
    return _redact_body(body, set(sensitive_fields))


def redact_response_headers(headers: dict[str, str], sensitive_fields: list[str]) -> dict[str, str]:
    return redact_headers(headers, set(sensitive_fields))
