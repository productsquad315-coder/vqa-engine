"""G17 -- rate-limit plan-time generation and the RateLimitDef config model."""

import pytest
from pydantic import ValidationError

from vqa.config import RateLimitDef
from vqa.rules import rate_limits


def test_default_expected_status_is_429_and_round_trips_into_the_test_metadata():
    definitions = [RateLimitDef(operation="search")]
    result = rate_limits.generate(definitions)
    assert len(result.tests) == 1
    test = result.tests[0]
    assert test.expected_status == 429
    assert test.metadata["rate_limit"]["expected_status"] == 429


def test_declared_expected_status_round_trips_into_the_test_metadata():
    definitions = [RateLimitDef(operation="search", expected_status=403)]
    result = rate_limits.generate(definitions)
    test = result.tests[0]
    assert test.expected_status == 403
    assert test.metadata["rate_limit"]["expected_status"] == 403


def test_expected_status_must_be_a_valid_http_status_code():
    with pytest.raises(ValidationError):
        RateLimitDef(operation="search", expected_status=99)
    with pytest.raises(ValidationError):
        RateLimitDef(operation="search", expected_status=600)
