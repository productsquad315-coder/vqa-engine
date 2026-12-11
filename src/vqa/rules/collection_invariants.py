from ..config import CollectionInvariantDef
from ._ids import IdAllocator
from .model import RuleResult, TestDefinition
def generate(definitions: list[CollectionInvariantDef]) -> RuleResult:
    ids = IdAllocator()
    return RuleResult(tests=[TestDefinition(ids.unique(f"{d.operation}.collection_invariants"), d.operation, "G18", {}, None, metadata={"kind":"collection_invariants", "collection":d.model_dump()}) for d in definitions])
