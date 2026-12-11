from ..config import RateLimitDef
from ._ids import IdAllocator
from .model import RuleResult, TestDefinition
def generate(definitions: list[RateLimitDef]) -> RuleResult:
    ids = IdAllocator()
    return RuleResult(tests=[TestDefinition(ids.unique(f"{d.operation}.rate_limit"), d.operation, "G17", {}, d.expected_status, metadata={"kind":"rate_limit", "rate_limit":d.model_dump()}) for d in definitions])
