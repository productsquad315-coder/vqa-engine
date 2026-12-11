"""The Coverage Gate.

Direct answer to pilot feedback: the engine never generated a single test
for `POST /admin/tenants` in one early pass, and that gap was silent -- the
report just had no rows for it. G1 already attempts a test for every
operation with exactly one declared 2xx status, so a real gap now only
shows up for an operation G1 declines (no 2xx response, or more than one)
that no declared case picks up either. Either way, it must fail the build
loudly, not produce a report with a hole in it.

Deliberately NOT numbered into the G1-G5(+) per-test rule series: like G0's
smoke gate, this is a pre-flight check over the whole plan, not a check
that runs against one test's response. An earlier pass called this "G4",
colliding with the already-locked G4 (contract check,
validation/contract_check.py) -- renamed here, V2 build doc M8.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..contract import ContractModel
from .model import Plan


@dataclass(frozen=True)
class CoverageGap:
    operation_id: str
    reason: str


class CoverageGapError(Exception):
    def __init__(self, gaps: list[CoverageGap]) -> None:
        self.gaps = gaps
        lines = [
            f"{len(gaps)} operation(s) have zero test coverage -- add a declared case, "
            f"or list them under qa.yaml's `coverage_exceptions` if this is intentional:"
        ]
        for gap in gaps:
            lines.append(f"  - {gap.operation_id}: {gap.reason}")
        super().__init__("\n".join(lines))


def find_coverage_gaps(
    plan: Plan, contract: ContractModel, exceptions: list[str] | None = None
) -> list[CoverageGap]:
    exceptions_set = set(exceptions or [])
    covered = {t.operation_id for t in plan.tests}
    skip_reasons: dict[str, str] = {}
    for skip in plan.skips:
        skip_reasons.setdefault(skip.operation_id, skip.reason)

    gaps: list[CoverageGap] = []
    for operation in contract.operations:
        if operation.operation_id in covered or operation.operation_id in exceptions_set:
            continue
        reason = skip_reasons.get(operation.operation_id, "no test generated or declared for this operation")
        gaps.append(CoverageGap(operation.operation_id, reason))
    return gaps


def check_spec_coverage(plan: Plan, contract: ContractModel, exceptions: list[str] | None = None) -> None:
    gaps = find_coverage_gaps(plan, contract, exceptions)
    if gaps:
        raise CoverageGapError(gaps)
