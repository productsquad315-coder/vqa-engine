"""`qa import-har` -- turns a recorded HAR (HTTP Archive) file into draft
declared cases (`cases/*.yaml`), the same artifact a person would otherwise
hand-write. Inspired by Keploy's record-and-replay idea (Apache-2.0; see
docs/KEPLOY_INTEGRATION.md for the full comparison) -- re-implemented from
scratch, not ported code, and deliberately NOT built on their capture
mechanism (eBPF, Linux-only) since a HAR file is something every browser's
DevTools, Postman, and most proxies can already export with zero new
infrastructure.

Deterministic, no AI, no network call -- same tier as `qa lint`/`qa plan`,
not `qa draft`. The whole point of a replay test is "this exact request,
once observed, should still behave the same way"; there is nothing here for
a model to decide.

Design, confirmed before writing any of this (see KEPLOY_INTEGRATION.md):
  - Body comparison is schema-shape only. A generated case sets expect.status
    to the status that was actually recorded, and leaves expect.body empty --
    G4's contract check (which runs on every declared case automatically)
    validates the body's SHAPE against the spec on replay; nothing here does
    a byte-for-byte diff, which would falsely fail on any dynamic value
    (an id, a timestamp) between the recording and the replay.
  - Only entries matching an operation already declared in the project's own
    OpenAPI spec are imported. An entry with no matching operation is
    reported and skipped, never guessed at.
  - Sensitive headers, and sensitive query-string/body field names (e.g.
    `?api_key=...`, a `password` field) are never copied into the written
    case at all -- not redacted-in-place, not masked, simply never written
    to disk. An endpoint that needs auth still gets it at replay time from
    the environment's own configured headers, exactly like every
    hand-written case already relies on; the case file itself only carries
    the parts of the request that are part of its own semantics, not its
    credentials. This does mean a dropped query/body secret can change
    whether the replayed request actually authenticates -- accepted
    deliberately: never writing a live credential to disk matters more than
    one replayed request matching its original status exactly.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from .contract import ContractModel, Operation
from .execution.redact import DEFAULT_SENSITIVE_FIELD_NAMES

# Case-insensitive: HTTP header names are case-insensitive on the wire, and
# HAR captures preserve whatever casing the client/browser happened to send.
_SENSITIVE_HEADER_NAMES = {
    "authorization",
    "cookie",
    "set-cookie",
    "proxy-authorization",
    "x-api-key",
    "x-auth-token",
    "x-csrf-token",
}

# Same field-name list the rest of the engine already redacts response/request
# bodies with (execution/redact.py) -- applied here to a recorded request's
# query string and body before anything is ever written to disk.
_SENSITIVE_FIELD_NAMES = DEFAULT_SENSITIVE_FIELD_NAMES

_PATH_PARAM_RE = re.compile(r"\{([^{}]+)\}")


class HarImportError(Exception):
    """A malformed HAR file -- not a per-entry problem, the whole file is unusable."""


@dataclass
class ImportedEntry:
    index: int
    method: str
    path: str  # the concrete path as captured, e.g. "/widgets/abc123"
    status: str  # "imported", "skipped_no_match", "skipped_unsupported_body", "skipped_malformed"
    operation_id: Optional[str] = None
    detail: Optional[str] = None
    case: Optional[dict[str, Any]] = None  # the CaseDef-shaped dict, present only when imported
    redacted_headers: list[str] = field(default_factory=list)
    # Dotted paths of query/body fields dropped before writing, e.g.
    # "query.api_key", "body.password" -- same "never written at all"
    # treatment as a sensitive header, just for the request's other parts.
    redacted_fields: list[str] = field(default_factory=list)


def load_har_entries(har_path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(har_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HarImportError(f"could not read {har_path} as JSON: {exc}") from exc
    try:
        return data["log"]["entries"]
    except (KeyError, TypeError) as exc:
        raise HarImportError(f"{har_path} doesn't look like a HAR file (no log.entries)") from exc


def _compile_template(path_template: str) -> re.Pattern:
    """Turns an OpenAPI path template ("/widgets/{widget_id}") into a regex
    that matches a concrete path and captures each param by name."""
    pattern = "^" + _PATH_PARAM_RE.sub(lambda m: f"(?P<{_safe_group(m.group(1))}>[^/]+)", re.escape(path_template).replace(r"\{", "{").replace(r"\}", "}")) + "$"
    return re.compile(pattern)


def _safe_group(name: str) -> str:
    # Path param names are usually already valid Python identifiers; this is
    # a defensive fallback for the rare one that isn't (e.g. a hyphen).
    return re.sub(r"\W", "_", name)


def match_operation(method: str, concrete_path: str, operations: tuple[Operation, ...]) -> Optional[tuple[Operation, dict[str, str]]]:
    """The matching operation and its extracted path-param values, or None.
    Prefers the operation with the most literal (non-templated) segments --
    the more specific match -- when more than one template could fit."""
    candidates = []
    for op in operations:
        if op.method.upper() != method.upper():
            continue
        template = _compile_template(op.path)
        m = template.match(concrete_path)
        if m:
            literal_segments = op.path.count("/") - op.path.count("{")
            candidates.append((literal_segments, op, m.groupdict()))
    if not candidates:
        return None
    candidates.sort(key=lambda c: c[0], reverse=True)
    _, op, params = candidates[0]
    # Map back from the regex-safe group name to the real param name.
    real_params = {}
    for p in op.path_parameters:
        real_params[p.name] = params.get(_safe_group(p.name))
    return op, real_params


def _redact_headers(raw_headers: list[dict[str, str]], extra_sensitive: set[str]) -> tuple[dict[str, str], list[str]]:
    kept: dict[str, str] = {}
    redacted: list[str] = []
    for h in raw_headers:
        name = h.get("name", "")
        value = h.get("value", "")
        if name.startswith(":"):  # HTTP/2 pseudo-headers (":authority", ":method", ...) -- not real headers
            continue
        if name.lower() in _SENSITIVE_HEADER_NAMES or name.lower() in extra_sensitive:
            redacted.append(name)
            continue
        kept[name] = value
    return kept, redacted


def _strip_sensitive_fields(value: Any, sensitive: set[str], path: str) -> tuple[Any, list[str]]:
    """Recursively drops any dict key matching a sensitive field name, at
    any depth -- not masked with a placeholder, simply absent from the
    result, same discipline as a sensitive header. Returns the value with
    those keys gone, plus the dotted path of each one removed (for
    reporting what was dropped, never what it was)."""
    if isinstance(value, dict):
        kept: dict[str, Any] = {}
        removed: list[str] = []
        for key, val in value.items():
            here = f"{path}.{key}" if path else key
            if key.lower() in sensitive:
                removed.append(here)
                continue
            sub_val, sub_removed = _strip_sensitive_fields(val, sensitive, here)
            kept[key] = sub_val
            removed.extend(sub_removed)
        return kept, removed
    if isinstance(value, list):
        kept_list: list[Any] = []
        removed = []
        for i, item in enumerate(value):
            sub_val, sub_removed = _strip_sensitive_fields(item, sensitive, f"{path}[{i}]")
            kept_list.append(sub_val)
            removed.extend(sub_removed)
        return kept_list, removed
    return value, []


def _query_from_url(url: str) -> dict[str, str]:
    from urllib.parse import parse_qsl

    return dict(parse_qsl(urlsplit(url).query))


def _parse_body(post_data: Optional[dict[str, Any]]) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Returns (body_dict, error). Only a JSON object body can become a
    CaseDef's `body` override (it's typed dict[str, Any]) -- anything else
    (a JSON array, form-encoded data, binary) is reported and skipped rather
    than forced into a shape that doesn't fit."""
    if post_data is None:
        return {}, None
    text = post_data.get("text")
    if text is None or text == "":
        return {}, None
    mime = (post_data.get("mimeType") or "").lower()
    if "json" not in mime:
        return None, f"request body content-type {mime!r} isn't JSON -- not imported"
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"request body isn't valid JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, f"request body is a JSON {type(parsed).__name__}, not an object -- not imported"
    return parsed, None


def import_entries(
    entries: list[dict[str, Any]], contract: ContractModel, extra_sensitive_fields: list[str]
) -> list[ImportedEntry]:
    extra_sensitive = {f.lower() for f in extra_sensitive_fields}
    sensitive_fields = _SENSITIVE_FIELD_NAMES | extra_sensitive
    out: list[ImportedEntry] = []
    for index, entry in enumerate(entries):
        try:
            request = entry["request"]
            response = entry["response"]
            method = request["method"]
            concrete_path = urlsplit(request["url"]).path
        except (KeyError, TypeError):
            out.append(ImportedEntry(index=index, method="?", path="?", status="skipped_malformed", detail="entry is missing request/response/method/url"))
            continue

        match = match_operation(method, concrete_path, contract.operations)
        if match is None:
            out.append(ImportedEntry(index=index, method=method, path=concrete_path, status="skipped_no_match", detail="no operation in the spec matches this method+path"))
            continue
        operation, path_params = match

        body, body_error = _parse_body(request.get("postData"))
        if body_error is not None:
            out.append(ImportedEntry(index=index, method=method, path=concrete_path, status="skipped_unsupported_body", operation_id=operation.operation_id, detail=body_error))
            continue

        req_headers, req_redacted = _redact_headers(request.get("headers") or [], extra_sensitive)
        query, query_redacted = _strip_sensitive_fields(_query_from_url(request["url"]), sensitive_fields, "query")
        body, body_redacted = _strip_sensitive_fields(body, sensitive_fields, "body")

        case: dict[str, Any] = {
            "name": f"recorded: {method} {concrete_path}",
            "operation": operation.operation_id,
            "path": path_params,
            "query": query,
            "body": body,
            "expect": {"status": response["status"]},
            "source": f"imported from HAR, entry #{index}",
        }
        if req_headers:
            case["headers"] = req_headers

        out.append(
            ImportedEntry(
                index=index, method=method, path=concrete_path, status="imported",
                operation_id=operation.operation_id, case=case, redacted_headers=req_redacted,
                redacted_fields=query_redacted + body_redacted,
            )
        )
    return out
