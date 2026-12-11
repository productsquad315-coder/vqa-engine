"""G12 -- Malformed body: a request body that isn't valid JSON at all.

Every other body rule (G2/G3/G6) sends well-formed JSON with a wrong
VALUE. None of them sends something a JSON parser itself rejects -- yet
that is a distinct failure path in real servers (the parser fails before
any schema validation runs), and one that routinely behaves badly: an
unhandled exception returning 500, or an undocumented status.

For every operation that takes a JSON request body, two variants (each its
own test, each replacing the whole body and declaring a JSON content type,
so the only thing wrong is that the bytes aren't JSON):
  truncated  -- a JSON object cut off mid-way
  not_json   -- plain text that was never JSON

The expectation is a client-error CLASS (any 4xx), never one exact code:
APIs legitimately differ between 400 and 422 for an unparseable body, and
guessing either would manufacture false failures. A 2xx (the server
accepted garbage) or a 5xx (the server crashed on it) is the real defect.
The ordinary contract check (G4) still applies on top, so a 4xx the spec
never documents is reported too -- an undocumented error response is a
real, if smaller, finding.

Path parameters and fixtures resolve exactly as they do for G1, so an
operation that needs a bound fixture is Blocked, not skipped silently.
"""

from __future__ import annotations

from ..baseline import Baseline
from ..contract import Operation
from .model import RuleResult, TestDefinition, expectation_metadata
from .request_ops import baseline_to_request

_MALFORMED_PAYLOADS: tuple[tuple[str, str], ...] = (
    ("truncated", '{"broken": '),
    ("not_json", "this is not json"),
)
_CLIENT_ERROR_RANGE = [400, 499]


def _takes_a_json_body(operation: Operation) -> bool:
    if operation.request_body_schema is None:
        return False
    content_type = operation.request_body_content_type
    return content_type is None or "json" in content_type.lower()


def generate(operation: Operation, baseline: Baseline) -> RuleResult:
    result = RuleResult()

    if not _takes_a_json_body(operation):
        return result

    for variant, payload in _MALFORMED_PAYLOADS:
        request = baseline_to_request(baseline)
        request["body"] = payload
        request["headers"] = {**request["headers"], "Content-Type": "application/json"}
        result.tests.append(
            TestDefinition(
                test_id=f"{operation.operation_id}.malformed.{variant}",
                operation_id=operation.operation_id,
                rule="G12",
                request=request,
                expected_status=None,
                blocked=baseline.blocked,
                blocked_reason=baseline.blocked_reason,
                metadata={
                    "variant": variant,
                    "expect": {"status_range": _CLIENT_ERROR_RANGE},
                    **expectation_metadata(
                        "inferred",
                        "HTTP semantics infer that malformed JSON should receive a client-error response",
                    ),
                },
            )
        )

    return result
