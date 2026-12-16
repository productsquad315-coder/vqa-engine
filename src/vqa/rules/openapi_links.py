"""G21 -- deterministic workflows from explicit OpenAPI response links."""
from ..contract import ContractModel
from ..config import ResourcesConfig
from ._ids import IdAllocator
from .model import RuleResult, SkipRecord, TestDefinition


def _json_pointer_to_path(expression: str):
    prefix = "$response.body#/"
    if not expression.startswith(prefix):
        return None
    parts = expression[len(prefix):].split("/")
    if not parts or any(not part or "." in part or "[" in part for part in parts):
        return None
    return "$." + ".".join(part.replace("~1", "/").replace("~0", "~") for part in parts)


def _bind_cleanup(value, capture: str):
    if isinstance(value, dict):
        return {key: _bind_cleanup(item, capture) for key, item in value.items()}
    if isinstance(value, list):
        return [_bind_cleanup(item, capture) for item in value]
    if isinstance(value, str):
        return value.replace("{id}", "${" + capture + "}")
    return value


def generate(contract: ContractModel, resources: ResourcesConfig | None = None) -> RuleResult:
    result = RuleResult()
    resources = resources or ResourcesConfig()
    ids = IdAllocator()
    for source in contract.operations:
        for response in source.responses.values():
            # A wildcard response such as 2XX is valid OpenAPI, but cannot
            # become a deterministic workflow expectation. Leave it visible
            # as a skip instead of inventing a concrete status.
            if not response.status_code.startswith("2"):
                continue
            for link in response.links:
                if not response.status_code.isdigit():
                    result.skips.append(SkipRecord("G21", source.operation_id, link.name, "link source response status is a wildcard, not a concrete expectation"))
                    continue
                if not contract.has(link.operation_id):
                    result.skips.append(SkipRecord("G21", source.operation_id, link.name, "link operationId is not in this contract"))
                    continue
                target = contract.get(link.operation_id)
                target_path, saves = {}, {}
                valid = True
                for parameter, expression in link.parameters.items():
                    matches = [p for p in target.parameters if p.name == parameter and p.location == "path"]
                    json_path = _json_pointer_to_path(expression)
                    if len(matches) != 1 or json_path is None:
                        valid = False; break
                    key = f"link_{source.operation_id}_{link.name}_{parameter}"
                    saves[key] = json_path; target_path[parameter] = "${" + key + "}"
                if not valid or not link.parameters:
                    result.skips.append(SkipRecord("G21", source.operation_id, link.name, "only body-derived links to uniquely named target path parameters are supported"))
                    continue
                success = next(iter(target.success_statuses), None)
                if success is None:
                    result.skips.append(SkipRecord("G21", source.operation_id, link.name, "linked target declares no 2xx response"))
                    continue
                cleanup = None
                ownership = "read-only link source"
                if source.method in {"POST", "PUT", "PATCH", "DELETE"}:
                    matches = [
                        (name, resource)
                        for name, resource in resources.resources.items()
                        if source.operation_id in resource.created_by
                    ]
                    if len(matches) != 1:
                        result.skips.append(SkipRecord(
                            "G21", source.operation_id, link.name,
                            "mutating link source has no unambiguous reviewed resource cleanup mapping",
                        ))
                        continue
                    resource_name, resource = matches[0]
                    capture = next((name for name, path in saves.items() if path == resource.id), None)
                    if capture is None:
                        result.skips.append(SkipRecord(
                            "G21", source.operation_id, link.name,
                            f"resource {resource_name!r} ID path {resource.id!r} is not captured by the link",
                        ))
                        continue
                    cleanup = {
                        "operation": resource.cleanup.operation,
                        "path": _bind_cleanup(resource.cleanup.path, capture),
                        "query": _bind_cleanup(resource.cleanup.query, capture),
                        "body": _bind_cleanup(resource.cleanup.body, capture),
                    }
                    ownership = f"GOVI-owned resource {resource_name!r}; cleanup uses {resource.cleanup.operation}"
                result.tests.append(TestDefinition(
                    ids.unique(f"{source.operation_id}.openapi_link.{link.name}"), source.operation_id, "G21", {}, None,
                    metadata={"kind":"workflow", "openapi_link": link.name, "workflow_steps":[
                        {"operation":source.operation_id,"save":saves,"expect":{"status":int(response.status_code),"body":{}}},
                        {"operation":target.operation_id,"path":target_path,"expect":{"status":int(success),"body":{}}},
                    ], "cleanup": cleanup, "mutation_policy": ownership},
                ))
    return result
