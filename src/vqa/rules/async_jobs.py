"""G16 -- opt-in polling of asynchronous job completion."""
from __future__ import annotations

from ..config import AsyncJobDef
from ._ids import IdAllocator
from .model import RuleResult, TestDefinition


def generate(definitions: list[AsyncJobDef]) -> RuleResult:
    ids = IdAllocator()
    return RuleResult(tests=[
        TestDefinition(ids.unique(f"{job.start_operation}.async_job"), job.start_operation, "G16", {}, None,
                       metadata={"kind": "async_job", "async_job": job.model_dump()})
        for job in definitions
    ])
