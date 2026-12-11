from ..config import ResourcesConfig
from .model import RuleResult, TestDefinition
def generate(resources: ResourcesConfig) -> RuleResult:
    return RuleResult(tests=[TestDefinition(f"{t.resource}.transition_{i}", t.allowed.operation, "G19", {}, None, metadata={"kind":"transition", "index":i}) for i,t in enumerate(resources.transitions)])
