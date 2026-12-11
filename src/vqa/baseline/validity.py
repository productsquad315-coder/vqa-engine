"""Local evidence that a positive generated request satisfies its contract.

This check sends no request. It catches invalid examples and generated values
before a happy-path test can claim the API rejected a valid input. Business
rules absent from the contract still need reviewed QA data.
"""

from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

from ..contract import Operation


def _contains_fixture(value: Any) -> bool:
    if isinstance(value, str):
        return value.startswith("<fixture:") and value.endswith(">")
    if isinstance(value, dict):
        return any(_contains_fixture(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_fixture(item) for item in value)
    return False


# Single-schema keywords, schema-list keywords and schema-map keywords: the only
# places a nested schema can sit (so `properties: {nullable: ...}` stays a name).
_SCHEMA_KEYS = ("items", "additionalProperties", "not", "contains", "propertyNames", "if", "then", "else")
_SCHEMA_LIST_KEYS = ("allOf", "anyOf", "oneOf", "prefixItems")
_SCHEMA_MAP_KEYS = ("properties", "patternProperties", "$defs", "definitions")


def to_json_schema(schema: Any) -> Any:
    """Rewrites OpenAPI 3.0 dialect into plain JSON Schema: boolean
    ``exclusiveMinimum``/``exclusiveMaximum`` become numeric bounds, and
    ``nullable`` (also Swagger's ``x-nullable``) admits ``null``. Without it the
    validator reads ``exclusiveMinimum: true`` as the number 1 and rejects valid
    values, and rejects the explicit nulls a nullable field allows."""
    if not isinstance(schema, dict):
        return schema
    out = dict(schema)
    for bound, exclusive in (("minimum", "exclusiveMinimum"), ("maximum", "exclusiveMaximum")):
        flag = out.get(exclusive)
        if isinstance(flag, bool):
            del out[exclusive]
            if flag and isinstance(out.get(bound), (int, float)) and not isinstance(out.get(bound), bool):
                out[exclusive] = out.pop(bound)
    if out.get("nullable") is True or out.get("x-nullable") is True:
        schema_type = out.get("type")
        if isinstance(schema_type, str):
            out["type"] = [schema_type, "null"]
        elif isinstance(schema_type, list) and "null" not in schema_type:
            out["type"] = [*schema_type, "null"]
        if isinstance(out.get("enum"), list) and None not in out["enum"]:
            out["enum"] = [*out["enum"], None]
        if "type" not in out and ("anyOf" in out or "oneOf" in out):
            key = "anyOf" if "anyOf" in out else "oneOf"
            out[key] = [*out[key], {"type": "null"}]
    for key in _SCHEMA_KEYS:
        if isinstance(out.get(key), dict):
            out[key] = to_json_schema(out[key])
    for key in _SCHEMA_LIST_KEYS:
        if isinstance(out.get(key), list):
            out[key] = [to_json_schema(item) for item in out[key]]
    for key in _SCHEMA_MAP_KEYS:
        if isinstance(out.get(key), dict):
            out[key] = {name: to_json_schema(sub) for name, sub in out[key].items()}
    return out


def _why(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0][:160] if text else type(exc).__name__


def schema_errors(value: Any, schema: Any) -> list[str]:
    """Raw validation messages for ``value`` against an OpenAPI/JSON schema.
    A schema the validator cannot evaluate (unknown ``type``, bad regex, runaway
    nesting) yields one message instead of an exception, so it counts as "not
    accepted" rather than aborting the whole plan."""
    try:
        validator = Draft202012Validator(to_json_schema(schema), format_checker=FormatChecker())
        return [
            f"{'.'.join(map(str, error.path))}: {error.message}" if error.path else error.message
            for error in validator.iter_errors(value)
        ]
    except Exception as exc:  # noqa: BLE001
        return [f"cannot validate the input schema: {_why(exc)}"]


def _validate(value: Any, schema: dict[str, Any], label: str) -> list[str]:
    if _contains_fixture(value):
        return []  # Checked again after the fixture resolves at execution time.
    if not isinstance(schema, dict) or not schema:
        return []
    if schema.get("nullable") and value is None:
        return []
    try:
        validator = Draft202012Validator(to_json_schema(schema), format_checker=FormatChecker())
        return [f"{label}{'.' + '.'.join(map(str, error.path)) if error.path else ''}: {error.message}"
                for error in validator.iter_errors(value)]
    except Exception as exc:  # noqa: BLE001 - UnknownType, bad regex, RecursionError... all mean "schema unusable"
        return [f"{label}: cannot validate the input schema: {_why(exc)}"]


# Where each parameter location lives in a request dict (see rules/request_ops).
_REQUEST_KEYS = {"path": "path", "query": "query", "header": "headers", "cookie": "cookies"}


def validate_positive_request(operation: Operation, request: dict[str, Any]) -> list[str]:
    """Return deterministic, actionable input errors for a positive request."""
    errors: list[str] = []
    for parameter in operation.parameters:
        values = request.get(_REQUEST_KEYS.get(parameter.location, parameter.location), {}) or {}
        if parameter.name not in values:
            if parameter.required:
                errors.append(f"{parameter.location}.{parameter.name}: required input is missing")
            continue
        errors.extend(_validate(values[parameter.name], parameter.schema, f"{parameter.location}.{parameter.name}"))
    if operation.request_body_required and request.get("body") is None:
        errors.append("body: required request body is missing")
    if request.get("body") is not None and operation.request_body_schema:
        errors.extend(_validate(request["body"], operation.request_body_schema, "body"))
    return errors


def _has_fixture_input(request: dict[str, Any]) -> bool:
    return any(_contains_fixture(request.get(key)) for key in ("query", "headers", "cookies", "body"))


def contradicts_contract(operation: Operation, request: dict[str, Any], expect_valid: bool) -> bool:
    """True when the contract settles that ``request`` is NOT what a test
    expects: a request meant to be accepted that the schema rejects, or one
    meant to be rejected that the schema fully accepts (a ``oneOf`` sibling
    absorbing a removed field, an enum that admits ``null``...). Such a test
    would blame the API for following the spec. Requests still carrying fixture
    placeholders cannot be judged locally and are never contradicted."""
    if _has_fixture_input(request):
        return False
    return (not validate_positive_request(operation, request)) != expect_valid
