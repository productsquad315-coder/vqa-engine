"""Loads an OpenAPI 3.0/3.1 spec into the flat, plain-Python Contract Model.

Wraps ``openapi-core`` for parsing/$ref-resolution/spec validation, but never
hands the raw openapi-core spec objects to callers outside this package --
everything is converted to plain dicts/lists/scalars before it leaves here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Union

from openapi_core import OpenAPI

from .model import HTTP_METHODS, ContractModel, Operation, Parameter, ResponseSpec


class SpecLoadError(Exception):
    """Raised when a spec file cannot be loaded or fails structural validation."""


def _to_plain(node: Any) -> Any:
    """Recursively resolve a jsonschema_path node into plain Python data.

    ``node.read_value()`` reveals a node's shape (dict/list/scalar) without
    resolving nested ``$ref``s; indexing into the node (``node[key]``) is what
    triggers ref resolution. So we use ``read_value()`` only to discover the
    keys/length, and recurse through indexing to actually dereference.
    """
    if hasattr(node, "read_value"):
        raw = node.read_value()
    else:
        raw = node

    if isinstance(raw, dict):
        return {k: _to_plain(node[k]) for k in raw.keys()}
    if isinstance(raw, list):
        return [_to_plain(node[i]) for i in range(len(raw))]
    return raw


def load_spec(spec_path: Union[str, Path]) -> OpenAPI:
    """Load and structurally validate a local OpenAPI spec file."""
    path = Path(spec_path)
    if not path.is_file():
        raise SpecLoadError(f"Spec file not found: {path}")
    try:
        return OpenAPI.from_file_path(str(path))
    except Exception as exc:  # openapi-core raises several distinct types
        raise SpecLoadError(f"Failed to load/validate spec {path}: {exc}") from exc


def _parameter_from(node: Any) -> Parameter:
    plain = _to_plain(node)
    return Parameter(
        name=plain["name"],
        location=plain["in"],
        required=bool(plain.get("required", False)),
        schema=plain.get("schema") or {},
    )


def _merge_parameters(
    path_level: list[Any], op_level: list[Any]
) -> tuple[Parameter, ...]:
    """Operation-level parameters override path-level ones of the same (name, in)."""
    merged: dict[tuple[str, str], Parameter] = {}
    for node in path_level:
        p = _parameter_from(node)
        merged[(p.name, p.location)] = p
    for node in op_level:
        p = _parameter_from(node)
        merged[(p.name, p.location)] = p
    return tuple(merged.values())


def _request_body_from(node: Any) -> tuple[Any, bool, Any]:
    if node is None:
        return None, False, None
    plain = _to_plain(node)
    required = bool(plain.get("required", False))
    content = plain.get("content") or {}
    # Prefer application/json; otherwise take the first declared content type.
    content_type = "application/json" if "application/json" in content else None
    if content_type is None and content:
        content_type = next(iter(content))
    schema = None
    if content_type is not None:
        schema = content.get(content_type, {}).get("schema")
    return schema, required, content_type


def _responses_from(node: Any) -> dict[str, ResponseSpec]:
    plain = _to_plain(node)
    out: dict[str, ResponseSpec] = {}
    for status_code, resp in plain.items():
        content = (resp or {}).get("content") or {}
        content_type = "application/json" if "application/json" in content else None
        if content_type is None and content:
            content_type = next(iter(content))
        schema = content.get(content_type, {}).get("schema") if content_type else None
        out[str(status_code)] = ResponseSpec(
            status_code=str(status_code), content_type=content_type, schema=schema
        )
    return out


_SUPPORTED_SCHEME_HEADER = {
    # (type, scheme-or-None) -> the header this engine can remove/corrupt on
    # the wire. Anything not listed here (oauth2, openIdConnect, an apiKey in
    # query/cookie) resolves to no auth_headers for that operation -- see
    # `_resolve_auth_headers`.
    ("http", "bearer"): "Authorization",
    ("http", "basic"): "Authorization",
}


def _resolve_auth_headers(
    op_security: Optional[list[dict[str, list[str]]]],
    global_security: list[dict[str, list[str]]],
    security_schemes: dict[str, dict[str, Any]],
) -> tuple[str, ...]:
    """G13's auth-header resolution. `op_security=None` means the operation
    has no `security` key of its own and inherits the spec's global default;
    an explicit `[]` (empty list) on either means "no auth required" per the
    OpenAPI spec, which correctly resolves to no auth_headers here too.

    Deliberately narrow: more than one requirement in the effective list
    means OR'd alternatives (satisfying any one is enough), and removing
    only one alternative's credentials wouldn't reliably prove anything --
    skipped rather than guessed at. A requirement needing a scheme type this
    engine can't manipulate on the wire skips the whole operation for the
    same reason: a half-correct probe would manufacture false findings."""
    effective = op_security if op_security is not None else global_security
    if len(effective) != 1:
        return ()
    requirement = effective[0]
    if not requirement:
        return ()  # an explicit {} inside the list also means "optional" -- no required auth
    headers: list[str] = []
    for scheme_name in requirement:
        scheme = security_schemes.get(scheme_name) or {}
        stype = scheme.get("type")
        if stype == "apiKey" and scheme.get("in") == "header" and scheme.get("name"):
            headers.append(scheme["name"])
            continue
        header = _SUPPORTED_SCHEME_HEADER.get((stype, scheme.get("scheme")))
        if header is None:
            return ()
        headers.append(header)
    seen: dict[str, None] = {}
    for h in headers:
        seen.setdefault(h, None)
    return tuple(seen)


def build_contract_model(openapi: OpenAPI, spec_path: str) -> ContractModel:
    """Walk the loaded spec (in document order) into a flat ContractModel."""
    spec = openapi.spec
    paths_node = spec["paths"]
    path_keys = list(paths_node.read_value().keys())

    spec_plain_keys = list(spec.read_value().keys())
    global_security = _to_plain(spec["security"]) if "security" in spec_plain_keys else []
    security_schemes: dict[str, dict[str, Any]] = {}
    if "components" in spec_plain_keys:
        components_keys = list(spec["components"].read_value().keys())
        if "securitySchemes" in components_keys:
            security_schemes = _to_plain(spec["components"]["securitySchemes"])

    operations: list[Operation] = []
    for path in path_keys:
        path_item = paths_node[path]
        path_item_plain_keys = list(path_item.read_value().keys())
        path_level_params = []
        if "parameters" in path_item_plain_keys:
            path_level_params = list(path_item["parameters"])

        for method in path_item_plain_keys:
            if method not in HTTP_METHODS:
                continue  # e.g. "parameters", "$ref", "summary" -- not an operation
            op_node = path_item[method]
            op_plain_keys = list(op_node.read_value().keys())

            operation_id = op_node["operationId"] if "operationId" in op_plain_keys else None
            if not operation_id:
                raise SpecLoadError(
                    f"Operation {method.upper()} {path} has no operationId; "
                    "every operation must declare one."
                )

            op_level_params = (
                list(op_node["parameters"]) if "parameters" in op_plain_keys else []
            )
            parameters = _merge_parameters(path_level_params, op_level_params)

            request_body_node = op_node["requestBody"] if "requestBody" in op_plain_keys else None
            body_schema, body_required, body_content_type = _request_body_from(request_body_node)

            responses = _responses_from(op_node["responses"])

            tags = tuple(_to_plain(op_node["tags"])) if "tags" in op_plain_keys else ()

            op_security = _to_plain(op_node["security"]) if "security" in op_plain_keys else None
            auth_headers = _resolve_auth_headers(op_security, global_security, security_schemes)

            operations.append(
                Operation(
                    operation_id=operation_id,
                    method=method.upper(),
                    path=path,
                    tags=tags,
                    parameters=parameters,
                    request_body_schema=body_schema,
                    request_body_required=body_required,
                    request_body_content_type=body_content_type,
                    responses=responses,
                    auth_headers=auth_headers,
                )
            )

    return ContractModel(spec_path=spec_path, operations=tuple(operations), openapi=openapi)


def load_contract(spec_path: Union[str, Path]) -> ContractModel:
    """Load a spec file straight into a ContractModel."""
    openapi = load_spec(spec_path)
    return build_contract_model(openapi, str(spec_path))
