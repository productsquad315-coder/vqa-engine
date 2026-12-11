"""G4 -- Contract check: every response, generated or declared, is validated
against the spec via openapi-core: declared status, body schema, content
type. Bodyless statuses (e.g. 204) skip body/content-type checks.

Pure function: takes an already-captured Response, never performs I/O.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from openapi_core.exceptions import OpenAPIError
from openapi_core.testing import MockRequest, MockResponse
from openapi_core.validation.response.exceptions import InvalidData

from ..contract import ContractModel, Operation
from ..execution.request_exec import render_path
from ..execution.transport import Response
from .model import CheckResult, FailureCategory

_REQUIRED_PROPERTY_RE = re.compile(r"^'(.+)' is a required property$")

# A fixed, never-dialled placeholder host (RFC 2606): MockRequest/MockResponse
# are pure data objects for openapi-core's offline schema matching, so the
# exact host never matters -- EXCEPT that openapi-core also matches the
# request's full path against the spec's own `servers[].url` to pick the
# right operation. A spec with a relative server ("/prod", as most
# AWS-API-Gateway-exported specs declare) needs that same "/prod" folded into
# the mock request's path, or openapi-core can't match it against any
# declared server and raises ServerNotFound -- which reads exactly like a
# real connection failure (it shares OpenAPIError with real transport
# errors this module never actually encounters) but isn't one: the real HTTP
# call already succeeded by the time this runs.
_PLACEHOLDER_HOST = "http://engine.invalid"


def _server_base(contract: ContractModel) -> tuple[str, str]:
    """(host_url, path_prefix) implied by the spec's first `servers[].url`,
    resolved against the placeholder host. No `servers` entry (most specs)
    resolves to (placeholder, "") -- unchanged from this module's old,
    always-hardcoded behavior."""
    openapi = contract.openapi
    servers = []
    if openapi is not None:
        try:
            servers = openapi.spec.read_value().get("servers") or []
        except Exception:
            servers = []
    server_url = (servers[0].get("url") or "") if servers else ""
    resolved = urljoin(_PLACEHOLDER_HOST, server_url) if server_url else _PLACEHOLDER_HOST
    parts = urlsplit(resolved)
    return f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")


def _mock_request(operation: Operation, request: dict[str, Any], contract: ContractModel) -> MockRequest:
    body = request.get("body")
    data = json.dumps(body).encode("utf-8") if body is not None else b""
    host_url, prefix = _server_base(contract)
    operation_path = render_path(operation.path, request.get("path", {}))
    return MockRequest(
        host_url=host_url,
        method=operation.method.lower(),
        path=prefix + operation_path,
        path_pattern=prefix + operation.path,
        args=request.get("query", {}),
        view_args=request.get("path", {}),
        headers=request.get("headers", {}),
        data=data,
        content_type="application/json",
    )


def _mock_response(response: Response) -> MockResponse:
    if response.body is None:
        data = b""
    elif response.is_json:
        data = json.dumps(response.body).encode("utf-8")
    elif isinstance(response.body, (bytes, bytearray)):
        data = bytes(response.body)
    else:
        data = str(response.body).encode("utf-8")
    content_type = response.content_type or "application/json"
    return MockResponse(data=data, status_code=response.status, headers=response.headers, content_type=content_type)


def _field_path_for(schema_error) -> str:
    path_parts = [str(p) for p in schema_error.absolute_path]
    if not path_parts:
        m = _REQUIRED_PROPERTY_RE.match(schema_error.message)
        if m:
            return m.group(1)
        return "<root>"
    return ".".join(path_parts)


def check_contract(operation: Operation, request: dict[str, Any], response: Response, contract: ContractModel) -> CheckResult:
    openapi = contract.openapi
    if openapi is None:
        raise RuntimeError("ContractModel has no attached openapi-core instance; cannot run G4")

    mock_request = _mock_request(operation, request, contract)
    mock_response = _mock_response(response)

    try:
        openapi.validate_response(mock_request, mock_response)
    except InvalidData as exc:
        schema_errors = list(getattr(exc.__cause__, "schema_errors", []) or [])
        if not schema_errors:
            return CheckResult.fail(
                FailureCategory.CONTRACT,
                reason=str(exc),
                expected=f"body matching the schema for status {response.status}",
                actual=response.body,
            )
        first = schema_errors[0]
        field_path = _field_path_for(first)
        return CheckResult.fail(
            FailureCategory.CONTRACT,
            reason=f"body.{field_path}: {first.message}",
            field_path=f"body.{field_path}",
            expected=getattr(first, "validator_value", None),
            actual=getattr(first, "instance", None),
            all_errors=[f"body.{_field_path_for(e)}: {e.message}" for e in schema_errors],
        )
    except OpenAPIError as exc:
        # Undeclared status (ResponseNotFound), content-type mismatch
        # (DataValidationError), or any other openapi-core validation error.
        return CheckResult.fail(
            FailureCategory.CONTRACT,
            reason=str(exc),
            expected=f"a declared response for {operation.operation_id}",
            actual=f"HTTP {response.status}, content-type {response.content_type!r}",
        )

    return CheckResult.ok(status=response.status)
