"""Customer-facing confidence states for API operation coverage.

This module deliberately knows nothing about the CLI, project configuration,
or report format.  It accepts mapping-shaped plan/coverage evidence so the
onboarding, preview, and reporting flows can all use the same conservative
classification later.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping


CONFIDENCE_STATES = (
    "covered",
    "safely_testable",
    "blocked",
    "unknown",
    "excluded_with_reason",
)


@dataclass(frozen=True)
class CoverageConfidence:
    """One operation's best-supported coverage confidence state."""

    operation_id: str
    confidence: str
    reason: str
    action: str
    executable: int = 0
    blocked: int = 0
    completed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CoverageConfidenceSummary:
    """A serializable, deterministic summary for a future CLI or report."""

    operations: tuple[CoverageConfidence, ...]
    counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_operations": len(self.operations),
            "counts": dict(self.counts),
            "operations": [operation.to_dict() for operation in self.operations],
        }


def _mapping(row: Mapping[str, Any] | object) -> Mapping[str, Any]:
    if isinstance(row, Mapping):
        return row
    serializer = getattr(row, "to_json_dict", None)
    if callable(serializer):
        value = serializer()
        if isinstance(value, Mapping):
            return value
    raise TypeError("coverage rows must be mappings or objects with to_json_dict()")


def _count(row: Mapping[str, Any], name: str) -> int:
    value = row.get(name, 0)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int) and value >= 0:
        return value
    return 0


def _completed_count(row: Mapping[str, Any]) -> int:
    """Accept common execution-summary shapes without coupling to a runner."""
    direct = max(_count(row, "completed"), _count(row, "executed"), _count(row, "result_count"))
    statuses = row.get("status_counts")
    if isinstance(statuses, Mapping):
        # A pass or failure is execution evidence.  Blocked/not-executed rows
        # are intentionally not treated as coverage.
        direct = max(direct, sum(
            value for status, value in statuses.items()
            if str(status) in {"Pass", "Fail"} and isinstance(value, int) and not isinstance(value, bool) and value > 0
        ))
    return direct


def _text(row: Mapping[str, Any], *names: str) -> str:
    for name in names:
        value = row.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def classify_operation(row: Mapping[str, Any] | object) -> CoverageConfidence:
    """Classify one operation from plan or execution coverage evidence.

    Precedence is intentional: an explicitly documented exclusion remains
    visible; completed evidence outranks a future plan; a runnable check is
    more useful than a separate blocked check; and all remaining ambiguity is
    called unknown rather than guessed.
    """
    data = _mapping(row)
    operation_id = data.get("operation_id")
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise ValueError("coverage row requires a non-empty operation_id")
    operation_id = operation_id.strip()
    executable = _count(data, "executable")
    blocked = _count(data, "blocked")
    completed = _completed_count(data)
    exclusion_reason = _text(data, "excluded_reason", "exclusion_reason")
    excluded = bool(data.get("excluded")) or bool(exclusion_reason)
    blocker = _text(data, "blocked_reason", "skip_reason", "reason")

    if excluded:
        reason = exclusion_reason or "Explicitly excluded from the reviewed scope."
        return CoverageConfidence(
            operation_id, "excluded_with_reason", reason,
            "Review the exclusion reason before treating this operation as out of scope.",
            executable, blocked, completed,
        )
    if completed:
        return CoverageConfidence(
            operation_id, "covered", f"{completed} completed check(s) provide execution evidence.",
            "Review the executed evidence and include this operation in the release decision.",
            executable, blocked, completed,
        )
    if executable:
        suffix = f" {blocked} additional check(s) remain blocked." if blocked else ""
        return CoverageConfidence(
            operation_id, "safely_testable", f"{executable} planned check(s) can run safely.{suffix}",
            "Approve and run the planned safe checks to create execution evidence.",
            executable, blocked, completed,
        )
    if blocked:
        detail = f" {blocker}" if blocker else ""
        return CoverageConfidence(
            operation_id, "blocked", f"{blocked} planned check(s) are blocked.{detail}",
            "Resolve the missing credential, sample data, fixture, or contract detail, then re-plan.",
            executable, blocked, completed,
        )
    detail = f" {blocker}" if blocker else ""
    return CoverageConfidence(
        operation_id, "unknown",
        "No completed, executable, blocked, or explicit exclusion evidence is available." + detail,
        "Add a contract, observed traffic, or an approved test case so Govi Testing Engine can assess this operation.",
        executable, blocked, completed,
    )


def summarize_coverage(rows: Iterable[Mapping[str, Any] | object]) -> CoverageConfidenceSummary:
    """Return stable classifications and category counts for every operation.

    Duplicate operation IDs are rejected: silently merging them would make a
    report look more certain than the evidence allows.
    """
    operations = [classify_operation(row) for row in rows]
    operations.sort(key=lambda item: item.operation_id)
    identifiers = [item.operation_id for item in operations]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("coverage rows must not contain duplicate operation_id values")
    counts = {state: 0 for state in CONFIDENCE_STATES}
    for operation in operations:
        counts[operation.confidence] += 1
    return CoverageConfidenceSummary(tuple(operations), counts)
