"""G13 -- Auth enforcement: does a declared security requirement actually get
checked, or does the operation quietly accept a request with no credentials
(or garbage ones)?

Inspired by Schemathesis's `ignored_auth` check (MIT-licensed; see
docs/SCHEMATHESIS_INTEGRATION.md for the full comparison) -- re-implemented
from scratch in VQA's own deterministic, spec-driven style, not ported code.

Two single-fault variants per operation whose `Operation.auth_headers` is
non-empty (resolved at spec-load time by contract/loader.py -- already
narrowed to the scheme types this engine can safely manipulate; see that
module's docstring for exactly which shapes qualify and which are skipped):

  no_auth       -- the request is sent with the relevant header(s) removed,
                   reusing the same `remove_headers` mechanism a declared
                   case's "missing API key" test already relies on.
  invalid_auth  -- the request is sent with the header(s) present but set to
                   a value that is definitely not a valid credential.

Both expect 401 or 403 (`status_range: [401, 403]`) -- either counts as
"enforced," matching how real APIs split between the two.
"""

from __future__ import annotations

from ..baseline import Baseline
from ..contract import Operation
from .model import RuleResult, TestDefinition
from .request_ops import baseline_to_request

_INVALID_CREDENTIAL = "invalid-credential-for-testing"
_ENFORCED_STATUS_RANGE = [401, 403]


def generate(operation: Operation, baseline: Baseline) -> RuleResult:
    result = RuleResult()

    if not operation.auth_headers or baseline.blocked:
        return result

    no_auth_request = baseline_to_request(baseline)
    result.tests.append(
        TestDefinition(
            test_id=f"{operation.operation_id}.auth.no_auth",
            operation_id=operation.operation_id,
            rule="G13",
            request=no_auth_request,
            expected_status=None,
            metadata={
                "variant": "no_auth",
                "remove_headers": list(operation.auth_headers),
                "expect": {"status_range": _ENFORCED_STATUS_RANGE},
            },
        )
    )

    invalid_auth_request = baseline_to_request(baseline)
    invalid_auth_request["headers"] = {
        **invalid_auth_request.get("headers", {}),
        **{header: _INVALID_CREDENTIAL for header in operation.auth_headers},
    }
    result.tests.append(
        TestDefinition(
            test_id=f"{operation.operation_id}.auth.invalid_auth",
            operation_id=operation.operation_id,
            rule="G13",
            request=invalid_auth_request,
            expected_status=None,
            metadata={
                "variant": "invalid_auth",
                "expect": {"status_range": _ENFORCED_STATUS_RANGE},
            },
        )
    )

    return result
