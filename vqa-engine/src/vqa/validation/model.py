"""Shared result types for the validation layer.

Everything in validation/ is pure: no I/O, no network calls -- it operates
only on already-captured Response objects (and the Contract Model), which
is what keeps it fully unit-testable without a live server.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class FailureCategory(str, Enum):
    CONTRACT = "contract"  # G4: undeclared status, schema violation, wrong content-type
    EXPECTATION = "expectation"  # declared-case expect block mismatch
    LATENCY = "latency"  # G5: threshold exceeded


@dataclass(frozen=True)
class CheckResult:
    passed: bool
    category: Optional[FailureCategory] = None
    reason: Optional[str] = None
    field_path: Optional[str] = None
    expected: Any = None
    actual: Any = None
    details: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def ok(**details: Any) -> "CheckResult":
        return CheckResult(passed=True, details=details)

    @staticmethod
    def fail(
        category: FailureCategory,
        reason: str,
        field_path: Optional[str] = None,
        expected: Any = None,
        actual: Any = None,
        **details: Any,
    ) -> "CheckResult":
        return CheckResult(
            passed=False,
            category=category,
            reason=reason,
            field_path=field_path,
            expected=expected,
            actual=actual,
            details=details,
        )
