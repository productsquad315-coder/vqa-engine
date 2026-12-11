"""Shared "render a request against an operation and send it" logic, used by
both fixtures.py (building preconditions) and the pytest plugin (running the
actual planned test)."""

from __future__ import annotations

import re
from typing import Any

from ..contract import Operation
from .transport import Response, Transport


def render_path(path_template: str, path_values: dict[str, Any]) -> str:
    def _sub(match: re.Match) -> str:
        name = match.group(1)
        if name not in path_values:
            raise KeyError(f"Path template {path_template!r} needs {{{name}}}, not supplied")
        return str(path_values[name])

    return re.sub(r"\{([^{}]+)\}", _sub, path_template)


def merge_body(base_body: Any, override_body: dict[str, Any] | None) -> Any:
    """Shallow-merges a step/case's body override on top of a resolved baseline body."""
    if not override_body:
        return base_body
    if isinstance(base_body, dict):
        return {**base_body, **override_body}
    return dict(override_body)


def execute(
    transport: Transport,
    operation: Operation,
    request: dict[str, Any],
    extra_headers: dict[str, str] | None = None,
) -> Response:
    path = render_path(operation.path, request.get("path", {}))
    headers = {**(extra_headers or {}), **request.get("headers", {})}
    return transport.send(
        operation.method,
        path,
        headers=headers,
        query=request.get("query", {}),
        json_body=request.get("body"),
    )
