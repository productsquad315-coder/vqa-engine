"""G15 -- opt-in pagination invariants for stable collection endpoints."""

from __future__ import annotations

from ..config import PaginationDef
from ._ids import IdAllocator
from .model import RuleResult, TestDefinition


def generate(definitions: list[PaginationDef]) -> RuleResult:
    result = RuleResult()
    ids = IdAllocator()
    for definition in definitions:
        result.tests.append(
            TestDefinition(
                test_id=ids.unique(f"{definition.operation}.pagination"),
                operation_id=definition.operation,
                rule="G15",
                request={},
                expected_status=None,
                metadata={"kind": "pagination", "pagination": definition.model_dump()},
            )
        )
    return result
