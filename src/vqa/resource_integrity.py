"""Resource-integrity gate: did this run leave anything behind?

Computed only from the run's append-only ``resource-ledger.jsonl``.  A run
fails the gate when a created resource has no recorded id (nothing can be
cleaned), a deletion failed, the resource was still readable after its
deletion, or a created resource was never cleaned at all.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .atomic_io import write_json_atomic
from .execution.ledger_journal import LEDGER_JOURNAL_NAME, REDACTED_ID, read_events

INTEGRITY_FILE_NAME = "resource-integrity.json"
LEDGER_SUMMARY_NAME = "resource-ledger.json"


@dataclass
class ResourceState:
    ref: str
    resource_name: str
    resource_id: Optional[str]
    operation_id: Optional[str]
    created_at: Optional[str]
    test_id: Optional[str] = None
    cleaned: bool = False
    readable: bool = False
    absent_verified: bool = False
    last_error: Optional[str] = None
    last_status: Optional[int] = None
    attempts: int = 0
    id_redacted: bool = False

    @property
    def orphan(self) -> bool:
        """Has an id yet is not provably gone. (An id-less create is a problem, not an orphan.)"""
        return self.resource_id is not None and (not self.cleaned or self.readable)

    def describe(self) -> dict[str, Any]:
        return {
            "ref": self.ref, "resource": self.resource_name, "id": self.resource_id,
            "operation": self.operation_id, "created_at": self.created_at,
            "test_id": self.test_id, "last_error": self.last_error,
            "cleanup_attempts": self.attempts,
            **({"id_redacted": True} if self.id_redacted else {}),
        }


def resource_states(events: list[dict[str, Any]]) -> list[ResourceState]:
    """Fold events into one state per created resource, in creation order."""
    states: dict[str, ResourceState] = {}
    for event in events:
        kind, ref = event.get("event"), event.get("ref")
        if not ref:
            continue
        if kind == "created":
            states[ref] = ResourceState(
                ref=ref, resource_name=event.get("resource_name", "?"),
                resource_id=event.get("resource_id"), operation_id=event.get("operation_id"),
                created_at=event.get("ts"), test_id=event.get("test_id"),
                last_error=event.get("reason") if event.get("resource_id") is None else None,
                id_redacted=bool(event.get("id_redacted")),
            )
            continue
        state = states.get(ref)
        if state is None:
            continue  # an event for a creation this journal never saw
        if kind == "cleanup_attempted":
            state.attempts += 1
        elif kind == "cleanup_succeeded":
            state.cleaned, state.readable, state.last_error = True, False, None
            state.last_status = event.get("status")
        elif kind == "cleanup_failed":
            state.cleaned = False
            state.last_error, state.last_status = event.get("reason"), event.get("status")
        elif kind == "absent_verified":
            state.readable, state.absent_verified = False, True
        elif kind == "still_readable":
            state.readable = True
            state.last_error, state.last_status = event.get("reason"), event.get("status")
    return list(states.values())


@dataclass
class IntegrityResult:
    passed: bool
    created: int
    cleaned: int
    orphans: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed, "created": self.created, "cleaned": self.cleaned,
            "orphans": self.orphans, "problems": self.problems,
        }


def _label(state: ResourceState) -> str:
    return f"{state.resource_name}={state.resource_id}"


def evaluate_states(states: list[ResourceState]) -> IntegrityResult:
    problems: list[str] = []
    orphans: list[dict[str, Any]] = []
    for state in states:
        if state.resource_id is None:
            problems.append(
                f"missing cleanup id: {state.operation_id} created {state.resource_name} but "
                f"the response exposed no id ({state.last_error or 'no reason recorded'}); it cannot be cleaned"
            )
        elif state.readable:
            problems.append(
                f"{_label(state)} still readable after deletion"
                + (f" (HTTP {state.last_status})" if state.last_status is not None else "")
            )
        elif not state.cleaned and state.attempts and state.last_error:
            problems.append(f"{_label(state)} deletion failed: {state.last_error}")
        elif not state.cleaned:
            problems.append(
                f"{_label(state)} was created by {state.operation_id} and never cleaned up"
                + (" (no cleanup was attempted)" if not state.attempts else "")
            )
        if state.orphan:
            orphans.append(state.describe())
    return IntegrityResult(
        passed=not problems,
        created=len(states),
        cleaned=sum(1 for s in states if s.cleaned and not s.readable),
        orphans=orphans,
        problems=problems,
    )


def evaluate_resource_integrity(run_dir: Path | str) -> IntegrityResult:
    events = read_events(Path(run_dir) / LEDGER_JOURNAL_NAME)
    return evaluate_states(resource_states(events))


def write_integrity_files(run_dir: Path | str) -> IntegrityResult:
    """Write resource-ledger.json (summary) and resource-integrity.json."""
    run_dir = Path(run_dir)
    states = resource_states(read_events(run_dir / LEDGER_JOURNAL_NAME))
    result = evaluate_states(states)
    summary = {
        "created": result.created,
        "cleaned": result.cleaned,
        "failed": sum(
            1 for s in states if s.resource_id is not None and not s.cleaned and s.attempts and s.last_error
        ),
        "orphans": result.orphans,
        "unidentified": [s.describe() for s in states if s.resource_id is None],
    }
    for name, payload in ((LEDGER_SUMMARY_NAME, summary), (INTEGRITY_FILE_NAME, result.to_json_dict())):
        write_json_atomic(run_dir / name, payload)
    return result


__all__ = [
    "IntegrityResult", "ResourceState", "evaluate_resource_integrity", "evaluate_states",
    "resource_states", "write_integrity_files", "REDACTED_ID",
]
