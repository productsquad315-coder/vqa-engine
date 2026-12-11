"""Human-readable spec exploration -- `qa describe`.

Direct QA-engineer feedback from an early pilot: understanding an
operation's actual required fields, nesting, constraints and error codes
meant someone writing throwaway Python against the raw OpenAPI JSON --
"depends on an AI assistant". This gives a QA engineer the same information
straight from the command line, in plain text, with no spec/JSON literacy
required.

    qa describe .                  -> every operation, one line each
    qa describe . provisionCode    -> full breakdown of one operation
"""

from __future__ import annotations

from typing import Any

from .contract import ContractModel, Operation, Parameter

_INDENT = "  "
_MAX_INLINE_ENUM_VALUES = 8


def format_operation_list(contract: ContractModel) -> str:
    lines = [f"{len(contract.operations)} operations in this spec:", ""]
    width = max((len(op.operation_id) for op in contract.operations), default=0)
    for op in contract.operations:
        tags = f" [{', '.join(op.tags)}]" if op.tags else ""
        lines.append(f"  {op.operation_id.ljust(width)}  {op.method:<6} {op.path}{tags}")
    lines.append("")
    lines.append("Run `qa describe . <operationId>` for the full field-by-field breakdown of one.")
    return "\n".join(lines)


def format_operation_detail(contract: ContractModel, operation_id: str) -> str:
    if not contract.has(operation_id):
        close = _suggest_close_matches(contract, operation_id)
        suggestion = f" Did you mean: {', '.join(close)}?" if close else ""
        raise KeyError(f"No operation called {operation_id!r} in this spec.{suggestion}")

    op = contract.get(operation_id)
    lines = [f"{op.operation_id}", f"{_INDENT}{op.method} {op.path}"]
    if op.tags:
        lines.append(f"{_INDENT}Tags: {', '.join(op.tags)}")
    lines.append("")

    if op.parameters:
        lines.append("Parameters:")
        for location in ("path", "query", "header"):
            params = [p for p in op.parameters if p.location == location]
            for p in params:
                lines.extend(_describe_parameter(p))
        lines.append("")
    else:
        lines.append("Parameters: (none)")
        lines.append("")

    if op.request_body_schema is not None:
        lines.append(f"Request body ({'required' if op.request_body_required else 'optional'}):")
        lines.extend(_describe_schema(op.request_body_schema, indent=1))
        lines.append("")
    else:
        lines.append("Request body: (none)")
        lines.append("")

    lines.append("Responses:")
    lines.extend(_describe_responses(op))
    return "\n".join(lines)


def _describe_responses(op: Operation) -> list[str]:
    """Groups status codes that share an identical body schema (e.g. every
    error status here returns the same ErrorEnvelope) so the shape is shown
    ONCE, not once per status -- a real operation can have 8+ error statuses
    all sharing one schema, and repeating a 30-value enum that many times
    buries the actually-different parts."""
    codes_in_order = sorted(op.responses.keys(), key=lambda s: (s.isdigit() is False, s))

    groups: list[tuple[list[str], Any]] = []  # (status codes, schema-or-None)
    for status_code in codes_in_order:
        resp = op.responses[status_code]
        schema = resp.schema if resp.has_body else None
        for codes, existing_schema in groups:
            if existing_schema == schema:
                codes.append(status_code)
                break
        else:
            groups.append(([status_code], schema))

    lines: list[str] = []
    for codes, schema in groups:
        labels = [f"{c} ({'success' if c.isdigit() and c.startswith('2') else 'error'})" for c in codes]
        header = ", ".join(labels) if len(labels) > 1 else labels[0]
        if schema is None:
            lines.append(f"{_INDENT}{header}: (no body)")
            continue
        lines.append(f"{_INDENT}{header}:")
        lines.extend(_describe_schema(schema, indent=2, required_only_note=False))
    return lines


def _describe_parameter(p: Parameter) -> list[str]:
    req = "required" if p.required else "optional"
    type_str = _type_str(p.schema)
    constraint_str = _constraints_str(p.schema)
    line = f"{_INDENT}{p.location:<6} {p.name:<28} {type_str:<10} {req}"
    if constraint_str:
        line += f"  ({constraint_str})"
    result = [line]
    description = p.schema.get("description")
    if description:
        result.append(f"{_INDENT * 2}{description}")
    return result


def _type_str(schema: dict[str, Any]) -> str:
    if "$ref" in schema:  # shouldn't happen post-dereference, but be safe
        return "object"
    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        return "|".join(_dedupe_preserve_order(schema_type))
    if schema_type is not None:
        return schema_type
    if "enum" in schema:
        return "enum"
    if "anyOf" in schema or "oneOf" in schema:
        # Two branches can differ only in extra constraints (e.g. a plain
        # string vs. a string with format=uri) and still both say "string"
        # -- collapse to avoid "string|string|null".
        branches = schema.get("anyOf") or schema.get("oneOf") or []
        return "|".join(_dedupe_preserve_order(_type_str(b) for b in branches))
    return "any"


def _dedupe_preserve_order(items) -> list[str]:
    seen: dict[str, None] = {}
    for item in items:
        seen.setdefault(item, None)
    return list(seen.keys())


def _constraints_str(schema: dict[str, Any]) -> str:
    parts = []
    if "minimum" in schema or "maximum" in schema:
        lo = schema.get("minimum", "-inf")
        hi = schema.get("maximum", "+inf")
        parts.append(f"range {lo}..{hi}")
    if "minLength" in schema or "maxLength" in schema:
        lo = schema.get("minLength", 0)
        hi = schema.get("maxLength", "?")
        parts.append(f"length {lo}..{hi}")
    if "minItems" in schema or "maxItems" in schema:
        lo = schema.get("minItems", 0)
        hi = schema.get("maxItems", "?")
        parts.append(f"items {lo}..{hi}")
    if schema.get("pattern"):
        parts.append(f"pattern {schema['pattern']}")
    if schema.get("enum"):
        enum_values = schema["enum"]
        shown = ", ".join(repr(v) for v in enum_values[:_MAX_INLINE_ENUM_VALUES])
        if len(enum_values) > _MAX_INLINE_ENUM_VALUES:
            shown += f", ... ({len(enum_values)} total)"
        parts.append(f"one of: {shown}")
    if "example" in schema:
        parts.append(f"e.g. {schema['example']!r}")
    elif schema.get("examples"):
        first = schema["examples"][0] if isinstance(schema["examples"], list) else schema["examples"]
        parts.append(f"e.g. {first!r}")
    if "default" in schema:
        parts.append(f"default {schema['default']!r}")
    return "; ".join(parts)


def _describe_schema(
    schema: dict[str, Any], indent: int, required_only_note: bool = True
) -> list[str]:
    schema_type = schema.get("type")
    if schema_type == "array":
        lines = [f"{_INDENT * indent}array, each item:"]
        lines.extend(_describe_schema(schema.get("items", {}), indent + 1, required_only_note=False))
        return lines

    if schema_type != "object" or "properties" not in schema:
        type_str = _type_str(schema)
        constraint_str = _constraints_str(schema)
        line = f"{_INDENT * indent}({type_str})"
        if constraint_str:
            line += f"  {constraint_str}"
        return [line]

    required = set(schema.get("required", []) or [])
    properties = schema.get("properties", {}) or {}
    lines = []
    if required_only_note and properties:
        lines.append(f"{_INDENT * indent}(* = required; unmarked = optional)")
    for name, prop_schema in properties.items():
        marker = "*" if name in required else " "
        type_str = _type_str(prop_schema)
        constraint_str = _constraints_str(prop_schema)
        line = f"{_INDENT * indent}{marker} {name:<28} {type_str}"
        if constraint_str:
            line += f"  ({constraint_str})"
        lines.append(line)
        description = prop_schema.get("description")
        if description:
            lines.append(f"{_INDENT * (indent + 1)}{description}")
        if prop_schema.get("type") == "object" and "properties" in prop_schema:
            lines.extend(_describe_schema(prop_schema, indent + 1, required_only_note=False))
        elif prop_schema.get("type") == "array":
            lines.extend(_describe_schema(prop_schema, indent + 1, required_only_note=False))
    return lines


def _suggest_close_matches(contract: ContractModel, operation_id: str) -> list[str]:
    needle = operation_id.lower()
    return [
        op.operation_id
        for op in contract.operations
        if needle in op.operation_id.lower() or op.operation_id.lower() in needle
    ][:5]
