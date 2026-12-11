"""G11 -- Error envelope contract: every 4xx/5xx response body is checked
against one project-declared JSON Schema (qa.yaml's `error_envelope_schema`),
in addition to (not instead of) G4's per-operation-per-status check.

Why this exists alongside G4: G4 validates a response against the schema
*that specific status code* declares in the spec. A field the API is
documented to always include on error (e.g. retry_after) can still be
missing from an individual status's schema in the spec without G4 ever
noticing -- this check applies one shared schema uniformly to every error
response the engine captures, regardless of which operation or status
produced it. `error_envelope_schema` is None by default (opt-in): a project
that hasn't declared one gets CheckResult.ok() unconditionally.
"""

from __future__ import annotations

from typing import Any, Optional

import jsonschema

from ..execution.transport import Response
from .model import CheckResult, FailureCategory


def check_error_envelope(response: Optional[Response], schema: Optional[dict[str, Any]]) -> CheckResult:
    if schema is None or response is None:
        return CheckResult.ok()
    if not (400 <= response.status < 600):
        return CheckResult.ok()
    if response.body is None:
        return CheckResult.ok()

    validator = jsonschema.Draft7Validator(schema)
    errors = sorted(validator.iter_errors(response.body), key=lambda e: list(e.absolute_path))
    if not errors:
        return CheckResult.ok()

    first = errors[0]
    field_path = ".".join(str(p) for p in first.absolute_path) or "<root>"
    return CheckResult.fail(
        FailureCategory.CONTRACT,
        reason=f"error envelope violation: body.{field_path}: {first.message}",
        field_path=f"body.{field_path}",
        expected=schema,
        actual=response.body,
        all_errors=[
            f"body.{'.'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}" for e in errors
        ],
    )
