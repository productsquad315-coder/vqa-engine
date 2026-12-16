"""G13 -- Auth enforcement: does a declared security requirement actually get
checked, or does the operation quietly accept a request with no credentials
(or garbage ones)?

Inspired by Schemathesis's `ignored_auth` check (MIT-licensed; see
docs/SCHEMATHESIS_INTEGRATION.md for the full comparison) -- re-implemented
from scratch in Govi Testing Engine's own deterministic, spec-driven style, not ported code.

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
from .model import RuleResult, TestDefinition, expectation_metadata
from .request_ops import baseline_to_request

_INVALID_CREDENTIAL = "invalid-credential-for-testing"
_ENFORCED_STATUS_RANGE = [401, 403]


def generate(operation: Operation, baseline: Baseline) -> RuleResult:
    result = RuleResult()

    if not operation.auth_headers or baseline.blocked:
        return result

    declared_enforcement = sorted(
        int(status) for status in operation.responses
        if status.isdigit() and 401 <= int(status) <= 403
    )
    if len(declared_enforcement) == 1:
        auth_expect = {"status": declared_enforcement[0]}
    elif declared_enforcement:
        auth_expect = {"status_range": [declared_enforcement[0], declared_enforcement[-1]]}
    else:
        auth_expect = {"status_range": _ENFORCED_STATUS_RANGE}
    expectation_source = (
        "declared authentication-enforcement response status"
        if declared_enforcement
        else "default authentication-enforcement range 401-403; no matching response is declared"
    )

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
                "expect": auth_expect,
                **expectation_metadata(
                    "declared" if declared_enforcement else "inferred",
                    expectation_source,
                ),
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
                "expect": auth_expect,
                **expectation_metadata(
                    "declared" if declared_enforcement else "inferred",
                    expectation_source,
                ),
            },
        )
    )

    return result
