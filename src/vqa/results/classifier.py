"""Classifies one test's checks into a single verdict.

Priority when more than one check fails: contract-check > error-envelope
(G11) > expectation-match > latency (the FIRST failing one, in that fixed
order, is the reported reason). Blocked/Not Executed are propagated straight
through -- they mean the test never actually ran, which is not the same as
it running and failing. EngineError is its own category: if validation
itself raises an unexpected exception (a bug in this codebase), that must
never be reported as a defect in the service under test.

"Not Executed" is reserved API surface, not currently produced by any
caller -- `execution/runner.py`'s own call to `classify()` never passes
`not_executed_reason`. Found via an adversarial pass: the status still has
full first-class treatment in reporting/excel.py's Dashboard and
Commitments Coverage, which is harmless (it just can never actually fire)
but shouldn't be mistaken for live, exercised behavior. If a future caller
needs it, this is already its contract and test coverage (see
test_results_classifier.py); until then, nothing produces it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..validation.model import CheckResult


@dataclass(frozen=True)
class Verdict:
    status: str  # "Pass" | "Fail" | "Blocked" | "Not Executed" | "EngineError"
    reason: Optional[str] = None
    failing_check: Optional[CheckResult] = None
    # Every failing check in priority order as (check name, CheckResult); the
    # verdict reason stays the first one, this keeps the ones it shadows.
    failed_checks: tuple = ()


def classify(
    contract_result: Optional[CheckResult] = None,
    expectation_result: Optional[CheckResult] = None,
    latency_result: Optional[CheckResult] = None,
    blocked_reason: Optional[str] = None,
    not_executed_reason: Optional[str] = None,
    engine_error: Optional[str] = None,
    error_envelope_result: Optional[CheckResult] = None,
) -> Verdict:
    if engine_error is not None:
        return Verdict("EngineError", engine_error)
    if blocked_reason is not None:
        return Verdict("Blocked", blocked_reason)
    if not_executed_reason is not None:
        return Verdict("Not Executed", not_executed_reason)

    failed = tuple(
        (name, result)
        for name, result in (
            ("contract", contract_result),
            ("error_envelope", error_envelope_result),
            ("expectation", expectation_result),
            ("latency", latency_result),
        )
        if result is not None and not result.passed
    )
    if failed:
        return Verdict("Fail", failed[0][1].reason, failed[0][1], failed)

    return Verdict("Pass")


def safe_check(fn: Callable[..., CheckResult], *args: Any, **kwargs: Any) -> tuple[Optional[CheckResult], Optional[str]]:
    """Runs a validation check, converting an unexpected exception into an
    EngineError message instead of letting it masquerade as a Fail."""
    try:
        return fn(*args, **kwargs), None
    except Exception as exc:  # a bug in THIS engine, not in the service under test
        return None, f"{fn.__module__}.{fn.__name__} raised {type(exc).__name__}: {exc}"
