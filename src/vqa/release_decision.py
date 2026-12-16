"""A small, explicit release decision derived from completed Govi Testing Engine evidence.

Raw test rows remain the source of truth.  This module gives each pilot user
the same short answer without pretending a passing subset is a production
certification: ready within reviewed scope, defects found, needs setup, or
cannot assess.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from .atomic_io import write_json_atomic, write_text_atomic


@dataclass(frozen=True)
class ReleaseDecision:
    outcome: str
    headline: str
    summary: str
    counts: dict[str, int]
    reasons: tuple[str, ...]
    next_actions: tuple[str, ...]
    scope: str = "reviewed Govi Testing Engine plan"

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["reasons"] = list(self.reasons)
        value["next_actions"] = list(self.next_actions)
        return value


def decide_release(
    rows: Iterable[Mapping[str, Any]], *, integrity_passed: bool = True, partial_run: bool = False,
) -> ReleaseDecision:
    """Make a conservative decision from completed result rows.

    ``ready`` means only that all checks in the reviewed Govi Testing Engine plan passed.  It
    is deliberately not a general production-certification claim.
    """
    counts: dict[str, int] = {}
    for row in rows:
        status = str(row.get("status") or "Unknown")
        counts[status] = counts.get(status, 0) + 1

    failures = counts.get("Fail", 0)
    blocked = counts.get("Blocked", 0) + counts.get("Not Executed", 0)
    engine_errors = counts.get("EngineError", 0)
    if partial_run or engine_errors:
        reasons = []
        if partial_run:
            reasons.append("this was a filtered or partial run")
        if engine_errors:
            reasons.append(f"{engine_errors} engine error(s) prevented reliable assessment")
        return ReleaseDecision(
            "cannot_assess", "CANNOT ASSESS", "; ".join(reasons) + ".",
            counts, tuple(reasons),
            ("Fix the runtime or run the complete reviewed plan before using this result for a release decision.",),
        )
    if not integrity_passed:
        return ReleaseDecision(
            "defects_found", "RELEASE BLOCKED", "Resource cleanup or ownership verification failed.", counts,
            ("Govi Testing Engine could not prove all test-created resources were cleaned up.",),
            ("Review resource-integrity.json and cleanup-required.json before another mutating run.",),
        )
    if failures:
        return ReleaseDecision(
            "defects_found", "DEFECTS FOUND", f"{failures} check(s) failed in the reviewed plan.", counts,
            (f"{failures} executed check(s) failed.",),
            ("Read findings.md, reproduce the highest-confidence finding, then rerun the affected checks after a fix.",),
        )
    if blocked:
        return ReleaseDecision(
            "needs_setup", "INSUFFICIENT COVERAGE", f"{blocked} planned check(s) did not execute.", counts,
            (f"{blocked} check(s) were blocked or not executed.",),
            ("Read the Blocked reasons in the report; add the missing credentials, test data, fixture, or contract detail and rerun.",),
        )
    if not counts:
        return ReleaseDecision(
            "cannot_assess", "CANNOT ASSESS", "No checks produced evidence.", counts,
            ("No completed test results were available.",),
            ("Run qa check, review the plan, then run the complete plan.",),
        )
    return ReleaseDecision(
        "ready", "READY WITHIN REVIEWED SCOPE",
        "Every check in the reviewed Govi Testing Engine plan passed. This is not a general production certification.", counts,
        (), ("Retain this verified bundle and compare it with the next release run.",),
    )


def write_release_decision(decision: ReleaseDecision, run_dir: Path) -> tuple[Path, Path]:
    """Write machine-readable and stakeholder-readable decision artifacts."""
    run_dir = Path(run_dir)
    json_path = run_dir / "release-decision.json"
    markdown_path = run_dir / "release-decision.md"
    write_json_atomic(json_path, decision.to_dict())
    lines = [f"# Govi Testing Engine release decision: {decision.headline}", "", decision.summary, "", "## Why", ""]
    if decision.reasons:
        lines.extend(f"- {reason}" for reason in decision.reasons)
    else:
        lines.append("- All completed checks passed.")
    lines.extend(["", "## Next action", ""])
    lines.extend(f"- {action}" for action in decision.next_actions)
    lines.extend(["", "## Result counts", ""])
    lines.extend(f"- {status}: {count}" for status, count in sorted(decision.counts.items()))
    lines.append("")
    write_text_atomic(markdown_path, "\n".join(lines))
    return json_path, markdown_path
