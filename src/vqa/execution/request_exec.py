"""Shared "render a request against an operation and send it" logic, used by
both fixtures.py (building preconditions) and the pytest plugin (running the
actual planned test).

Failure kinds. ``execute`` raises ``RequestConstructionError`` (exported here,
defined in transport.py) when the ENGINE cannot build a legal wire request
for the contract: a parameter/body serialization with no wire form, a
structured body for a media type the engine cannot encode, or a missing
required path value (``MissingPathValueError``, also a KeyError for older
callers). Nothing has been sent when it is raised. It is not an API defect and
not a transport failure; a runner must report it as cause "request
construction". ``TransportError`` is a send failure; every HTTP status is a Response.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional
from urllib.parse import quote

from ..contract import Operation
from .transport import (
    MissingPathValueError,
    RequestConstructionError,
    Response,
    Transport,
    _stringify,
    encode_query,
    serialize_header_value,
    serialize_path_value,
)

__all__ = [
    "RequestConstructionError", "MissingPathValueError", "execute", "render_path", "merge_body",
    "merge_cookies", "with_cookies", "accept_header_for", "SYNTHESIZED_UPLOAD_FILENAME",
]

SYNTHESIZED_UPLOAD_FILENAME = "vqa-upload.txt"


def render_path(path_template: str, path_values: dict[str, Any], parameters: tuple = ()) -> str:
    """Fill `{name}` placeholders; `parameters` (path Parameters) supply each
    one's style so arrays/objects and label/matrix render per OpenAPI."""
    styles = {p.name: p.serialization for p in parameters if p.location == "path"}

    def _sub(match: re.Match) -> str:
        name = match.group(1)
        if name not in path_values:
            raise MissingPathValueError(f"Path template {path_template!r} needs {{{name}}}, not supplied")
        return serialize_path_value(name, path_values[name], styles.get(name, (None, None)))

    return re.sub(r"\{([^{}]+)\}", _sub, path_template)


def merge_body(base_body: Any, override_body: dict[str, Any] | None) -> Any:
    """Shallow-merges a step/case's body override on top of a resolved baseline body."""
    if not override_body:
        return base_body
    if isinstance(base_body, dict):
        return {**base_body, **override_body}
    return dict(override_body)


def _cookie_pairs(header: str) -> list[tuple[str, str]]:
    pairs = []
    for part in header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            pairs.append((name, value))
    return pairs


def merge_cookies(headers: dict[str, str], cookies: dict[str, Any] | None) -> dict[str, str]:
    """Folds `request["cookies"]` ({name: value}) into ONE `Cookie` header.

    An explicit Cookie header already in `headers` is kept and wins on a
    same-name cookie (it is the more deliberate statement: a declared case or
    the environment). Values are percent-encoded so a `;`, `,`, space or `"`
    in a value cannot split or corrupt the header (RFC 6265 cookie-octets).
    """
    if not cookies:
        return headers
    existing_key = next((k for k in headers if k.lower() == "cookie"), None)
    explicit = headers[existing_key] if existing_key else ""
    taken = {name for name, _ in _cookie_pairs(explicit)}
    extra = [
        f"{name}={quote(_stringify(value), safe=chr(33) + '#$&' + chr(39) + '()*+-./:<=>?@[]^_`{|}~')}"
        for name, value in cookies.items()
        if name not in taken and value is not None
    ]
    if not extra:
        return headers
    merged = "; ".join(part for part in (explicit.strip().rstrip(";"), "; ".join(extra)) if part)
    return {**{k: v for k, v in headers.items() if k != existing_key}, (existing_key or "Cookie"): merged}


def with_cookies(request: dict[str, Any], baseline: Any, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Carries a baseline's `cookies` ({name: value}, `in: cookie` parameters)
    into a request dict built from it. The key is only added when there is
    something to send, so cookie-less requests keep their exact old shape."""
    cookies = {**(getattr(baseline, "cookies", None) or {}), **(extra or {})}
    if cookies:
        request["cookies"] = cookies
    return request


def _is_json_type(media_type: Optional[str]) -> bool:
    return media_type is not None and "json" in media_type.lower()


def accept_header_for(operation: Operation) -> Optional[str]:
    """`Accept` from the operation's declared response media types: JSON when
    any is declared, else the first declared (2xx responses first). None when
    the contract declares no response body."""
    declared: list[str] = []
    for code in sorted(operation.responses, key=lambda c: (not c.startswith("2"), c)):
        content_type = operation.responses[code].content_type
        if content_type and content_type not in declared:
            declared.append(content_type)
    if not declared:
        return None
    return (
        next((t for t in declared if t.lower() == "application/json"), None)
        or next((t for t in declared if _is_json_type(t)), None)
        or declared[0]
    )


def _file_payload(value: Any) -> Any:
    """A string for a `format: binary` field becomes a deterministic file part."""
    if isinstance(value, str):
        return {"name": SYNTHESIZED_UPLOAD_FILENAME, "mimeType": "text/plain", "buffer": value.encode("utf-8")}
    return value


def _binary_fields(schema: Any) -> tuple[set[str], set[str]]:
    """(scalar binary fields, array-of-binary fields) of an object body schema."""
    scalars: set[str] = set()
    arrays: set[str] = set()
    properties = schema.get("properties") if isinstance(schema, dict) else None
    for name, prop in (properties or {}).items():
        if not isinstance(prop, dict):
            continue
        if prop.get("format") == "binary":
            scalars.add(name)
        elif prop.get("type") == "array" and isinstance(prop.get("items"), dict) \
                and prop["items"].get("format") == "binary":
            arrays.add(name)
    return scalars, arrays


def _with_file_parts(operation: Operation, body: dict[str, Any]) -> dict[str, Any]:
    scalars, arrays = _binary_fields(operation.request_body_schema)
    if not scalars and not arrays:
        return body
    out = dict(body)
    for name in scalars & body.keys():
        out[name] = _file_payload(body[name])
    for name in arrays & body.keys():
        if isinstance(body[name], list):
            out[name] = [_file_payload(item) for item in body[name]]
    return out


_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_FORBIDDEN_HEADER_CHARS = (chr(0), chr(10), chr(13))


def validate_headers(headers: dict[str, Any]) -> None:
    """Refuse a header that could split the request (CR/LF/NUL in a name or
    value, e.g. from a config value, QA data, or a value saved from a response).
    Only the header NAME is reported: the value may be a credential."""
    for name, value in headers.items():
        text = value if isinstance(value, str) else _stringify(value)
        if not isinstance(name, str) or not _HEADER_NAME.match(name):
            raise RequestConstructionError("a request header has an invalid name (illegal characters); nothing was sent")
        if any(ch in text for ch in _FORBIDDEN_HEADER_CHARS):
            raise RequestConstructionError(
                f"header {name!r} contains a line break or NUL character, which would corrupt the request; nothing was sent"
            )


def execute(
    transport: Transport,
    operation: Operation,
    request: dict[str, Any],
    extra_headers: dict[str, str] | None = None,
) -> Response:
    path = render_path(operation.path, request.get("path", {}), operation.parameters)
    headers = merge_cookies({**(extra_headers or {}), **request.get("headers", {})}, request.get("cookies"))
    header_params = {p.name.lower(): p for p in operation.parameters if p.location == "header"}
    headers = {
        name: serialize_header_value(name, value, header_params[name.lower()].serialization)
        if name.lower() in header_params and isinstance(value, (list, tuple, dict)) else value
        for name, value in headers.items()
    }
    validate_headers(headers)
    if not any(name.lower() == "accept" for name in headers):
        accept = accept_header_for(operation)
        if accept:
            headers = {**headers, "Accept": accept}
    body = request.get("body")
    content_type = operation.request_body_content_type
    explicit_content_type = any(name.lower() == "content-type" for name in headers)
    body_kwargs: dict[str, Any] = {}
    if body is not None and not isinstance(body, dict):
        # A deliberately wrong-typed/malformed body (G6, G12) has no field/value
        # pairs to encode; it is the caller's payload.
        if isinstance(body, str) and not explicit_content_type and _is_json_type(content_type):
            body = json.dumps(body)  # G6: valid JSON of the wrong type, not unparseable bytes
        body_kwargs = {"json_body": body}
        if not explicit_content_type and content_type and (isinstance(body, str) or content_type != "application/json"):
            headers = {**headers, "Content-Type": content_type}
    elif body is not None and content_type == "application/x-www-form-urlencoded":
        body_kwargs = {"form_body": body}
    elif body is not None and content_type == "multipart/form-data":
        body_kwargs = {"multipart_body": _with_file_parts(operation, body)}
    elif body is not None and content_type and not _is_json_type(content_type) and not explicit_content_type:
        raise RequestConstructionError(
            f"{operation.operation_id}: request media type {content_type!r} cannot be built from a structured "
            "body; the engine encodes JSON, urlencoded forms and multipart only"
        )
    else:
        body_kwargs = {"json_body": body}
        if body is not None and content_type and content_type != "application/json" and not explicit_content_type:
            headers = {**headers, "Content-Type": content_type}
    if operation.request_body_encoding and ("form_body" in body_kwargs or "multipart_body" in body_kwargs):
        body_kwargs["encoding"] = operation.request_body_encoding
    query = request.get("query", {})
    if any(isinstance(value, (list, tuple, dict)) for value in query.values()):
        styles = {
            parameter.name: parameter.serialization
            for parameter in operation.parameters
            if parameter.location == "query"
        }
        query = encode_query(query, styles)
    return transport.send(
        operation.method,
        path,
        headers=headers,
        query=query,
        **body_kwargs,
    )
