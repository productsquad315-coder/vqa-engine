"""Redacts secrets from a request/response BEFORE it is ever logged or
serialized to disk. Called at capture time (in the pytest plugin), never as
a later post-processing pass over already-written files.
"""

from __future__ import annotations

import copy
import re
from typing import Any
from urllib.parse import unquote_plus

REDACTED = "***REDACTED***"

# Always redacted, regardless of project config -- header names are matched
# case-insensitively, body field names are matched case-insensitively too.
DEFAULT_SENSITIVE_HEADERS = {
    "authorization", "proxy-authorization", "x-api-key", "x-auth-token", "cookie", "set-cookie",
}
DEFAULT_SENSITIVE_FIELD_NAMES = {
    "token", "api_key", "apikey", "password", "secret",
    "access_token", "refresh_token", "id_token", "client_secret", "passwd",
}


def _matches(name: str, sensitive_names: set[str]) -> bool:
    return name.lower() in {s.lower() for s in sensitive_names}


# Headers whose value is a URL (a redirect target often carries ?token=...).
_URL_HEADERS = {"location", "content-location", "referer", "refresh", "link", "x-redirect-url"}
_URL_PARAM_RE = re.compile(r"([?&#;])([^=&#;\s]+)=([^&#;\s>\"']*)")


def _redact_url_params(value: str, sensitive: set[str]) -> str:
    def sub(match: re.Match) -> str:
        name = unquote_plus(match.group(2))
        if _matches(name, sensitive) and match.group(3):
            return f"{match.group(1)}{match.group(2)}={REDACTED}"
        return match.group(0)

    return _URL_PARAM_RE.sub(sub, value)


def redact_headers(headers: dict[str, str], extra_sensitive: set[str]) -> dict[str, str]:
    sensitive = DEFAULT_SENSITIVE_HEADERS | extra_sensitive
    field_names = DEFAULT_SENSITIVE_FIELD_NAMES | extra_sensitive
    out: dict[str, str] = {}
    for key, value in headers.items():
        if _matches(key, sensitive):
            out[key] = REDACTED
        elif key.lower() in _URL_HEADERS and isinstance(value, str):
            out[key] = _redact_url_params(value, field_names)
        else:
            out[key] = value
    return out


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
    if isinstance(out.get("cookies"), dict):
        # Every cookie value is session state; the names stay for diagnosis.
        out["cookies"] = {name: REDACTED for name in out["cookies"]}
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


def collect_secret_values(
    sensitive_fields: list[str], *, headers: dict[str, Any] | None = None, body: Any = None
) -> set[str]:
    """The literal values sitting under sensitive header/field names, so they
    can be scrubbed out of free text (a failure reason quotes the response
    value it saw, e.g. "body.token: expected 'x', got '<the real token>'")."""
    found: set[str] = set()
    extra = set(sensitive_fields)
    for key, value in (headers or {}).items():
        if _matches(key, DEFAULT_SENSITIVE_HEADERS | extra) and isinstance(value, str) and value:
            found.add(value)
            # "Bearer abc" is often echoed as just "abc".
            found.add(value.rsplit(" ", 1)[-1])
            if key.lower() in ("cookie", "set-cookie"):
                # Each cookie VALUE is a credential on its own: a failure
                # reason may quote "sid=abc" as just "abc". Cookie: a=1; b=2 /
                # Set-Cookie: sid=abc; Path=/ (several joined by newlines).
                for line in value.splitlines():
                    parts = line.split(";") if key.lower() == "cookie" else line.split(";")[:1]
                    for part in parts:
                        _, sep, cookie_value = part.strip().partition("=")
                        if sep and cookie_value.strip():
                            found.add(cookie_value.strip())
    sensitive = DEFAULT_SENSITIVE_FIELD_NAMES | extra

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, val in node.items():
                if _matches(str(key), sensitive):
                    if isinstance(val, (str, int, float)) and not isinstance(val, bool) and str(val):
                        found.add(str(val))
                else:
                    walk(val)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(body)
    return found


def scrub_text(text: str | None, secrets: set[str]) -> str | None:
    if not text:
        return text
    for secret in sorted(secrets, key=len, reverse=True):
        if len(secret) >= 4:
            text = text.replace(secret, REDACTED)
    return text


def scrub_deep(node: Any, secrets: set[str]) -> Any:
    """Recursively scrub a resolved secret VALUE out of any string anywhere
    in a nested dict/list/str structure, regardless of which field it's
    under. Name-based redaction (redact_request/redact_headers) only catches
    a secret sitting under a RECOGNIZED sensitive field name -- a project's
    own header (e.g. "X-Tenant-Secret") or data field (e.g. "note") can hold
    a resolved ${secret:NAME} value under a name this module has never heard
    of. This catches that case by matching the actual value, not the name."""
    if isinstance(node, str):
        return scrub_text(node, secrets)
    if isinstance(node, dict):
        return {scrub_deep(k, secrets): scrub_deep(v, secrets) for k, v in node.items()}
    if isinstance(node, list):
        return [scrub_deep(v, secrets) for v in node]
    return node
