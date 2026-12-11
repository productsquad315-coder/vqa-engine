"""G11 -- error envelope contract: catches a field (e.g. retry_after) the API
documents as part of every error response, even when an individual
operation's own spec schema doesn't require it (so G4 wouldn't catch it)."""

from vqa.execution.transport import Response
from vqa.validation.error_envelope_check import check_error_envelope

SCHEMA = {
    "type": "object",
    "required": ["error_code", "message", "retry_after"],
    "properties": {
        "error_code": {"type": "string"},
        "message": {"type": "string"},
        "retry_after": {"type": "number"},
    },
}


def _response(status, body):
    return Response(status=status, headers={}, body=body, elapsed_ms=5.0)


def test_no_schema_configured_always_passes():
    result = check_error_envelope(_response(500, {}), None)
    assert result.passed


def test_success_response_is_never_checked_even_with_a_schema_configured():
    result = check_error_envelope(_response(200, {}), SCHEMA)
    assert result.passed


def test_error_response_missing_a_required_envelope_field_fails():
    result = check_error_envelope(_response(500, {"error_code": "X", "message": "boom"}), SCHEMA)
    assert not result.passed
    assert "retry_after" in result.reason


def test_error_response_matching_the_envelope_passes():
    body = {"error_code": "X", "message": "boom", "retry_after": 5}
    result = check_error_envelope(_response(429, body), SCHEMA)
    assert result.passed


def test_no_response_never_crashes():
    result = check_error_envelope(None, SCHEMA)
    assert result.passed


def test_bodyless_error_response_never_crashes():
    result = check_error_envelope(_response(500, None), SCHEMA)
    assert result.passed
