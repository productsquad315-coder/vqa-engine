"""Declared-case expectation matcher: status + dotted-path body field checks.

If an expected value is a list, the check passes when EVERY item in the
expected list matches SOME item in the actual list (subset matching, not
positional) -- the locked behavior for checks like "this event appears in
the audit history". A dict match is itself a subset match (every key the
expected dict names must be present and equal in the actual value) so that
list-of-dicts subset matching composes naturally. Fields not mentioned in
`expect` are ignored entirely.
"""

from __future__ import annotations

from typing import Any

from .model import CheckResult, FailureCategory

_MISSING = object()


def get_by_dotted_path(data: Any, path: str) -> Any:
    node = data
    for segment in path.split("."):
        if not isinstance(node, dict) or segment not in node:
            return _MISSING
        node = node[segment]
    return node


def _values_equal(expected: Any, actual: Any) -> bool:
    # Python treats True == 1 and False == 0; JSON does not.
    if isinstance(expected, bool) != isinstance(actual, bool):
        return False
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(key in actual and _values_equal(v, actual[key]) for key, v in expected.items())
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return False
        return all(any(_values_equal(exp_item, act_item) for act_item in actual) for exp_item in expected)
    return expected == actual


def check_expectation(expect: dict[str, Any], response) -> CheckResult:
    """`expect` is {"status": int, "body": {dotted_path: expected_value, ...}}.

    Instead of an exact "status", an expectation may give "status_range":
    [low, high] (inclusive) -- used when the right answer is a class of
    status, not one specific code (e.g. any 4xx for a malformed request
    body, where APIs legitimately differ between 400 and 422).
    """
    if response is None:
        return CheckResult.fail(
            FailureCategory.EXPECTATION, "no response received", expected=expect.get("status"), actual=None
        )

    status_range = expect.get("status_range")
    if status_range is not None:
        low, high = status_range
        if not (low <= response.status <= high):
            return CheckResult.fail(
                FailureCategory.EXPECTATION,
                f"expected a status between {low} and {high}, got {response.status}",
                field_path="status",
                expected=f"{low}-{high}",
                actual=response.status,
            )
    elif "status" in expect and response.status != expect["status"]:
        return CheckResult.fail(
            FailureCategory.EXPECTATION,
            f"expected status {expect['status']}, got {response.status}",
            field_path="status",
            expected=expect["status"],
            actual=response.status,
        )

    for field_path, expected_value in (expect.get("body") or {}).items():
        actual_value = get_by_dotted_path(response.body, field_path)
        if actual_value is _MISSING:
            return CheckResult.fail(
                FailureCategory.EXPECTATION,
                f"body.{field_path}: field is missing from the response",
                field_path=f"body.{field_path}",
                expected=expected_value,
                actual=None,
            )
        if not _values_equal(expected_value, actual_value):
            return CheckResult.fail(
                FailureCategory.EXPECTATION,
                f"body.{field_path}: expected {expected_value!r}, got {actual_value!r}",
                field_path=f"body.{field_path}",
                expected=expected_value,
                actual=actual_value,
            )

    return CheckResult.ok()
