"""Shared types produced by every generation rule (G1/G2/G3)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class TestDefinition:
    test_id: str
    operation_id: str
    rule: str  # "G1" | "G2" | "G3" | "declared_case" (M6)
    request: dict[str, Any]
    expected_status: Optional[int]
    blocked: bool = False
    blocked_reason: Optional[str] = None
    # Free-form, rule-specific context: which field/edge produced this test,
    # a declared case's `source`, etc. Never used for execution -- only for
    # reporting/debugging.
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "test_id": self.test_id,
            "operation_id": self.operation_id,
            "rule": self.rule,
            "request": self.request,
            "expected_status": self.expected_status,
            "blocked": self.blocked,
            "blocked_reason": self.blocked_reason,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class SkipRecord:
    """A rule declining to generate a test for a field/operation, and why."""

    rule: str
    operation_id: str
    field: Optional[str]
    reason: str

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "operation_id": self.operation_id,
            "field": self.field,
            "reason": self.reason,
        }


@dataclass
class RuleResult:
    tests: list[TestDefinition] = field(default_factory=list)
    skips: list[SkipRecord] = field(default_factory=list)
