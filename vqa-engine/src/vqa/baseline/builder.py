"""Builds ONE valid baseline request per operation.

Value resolution priority (locked, see build doc §7/§9):
  1. QA data file (data/common.yaml)
  2. Environment data (data/env/<environment>.yaml) -- overrides (1)
  3. A resource fixture binding (resources.yaml `bind`)
  4. The schema's `example`/`examples`
  5. The schema's `default`, or the first `enum` value
  6. A fixed constant per JSON Schema type/format (a total fallback -- this
     always produces *some* value for a typed field)

Field inclusion: only required fields, plus any optional field explicitly
supplied in QA data (common or env), at any nesting depth.

Blocking: a field only ever goes unresolved if it *needs* a fixture and none
is bound for it. Only path parameters are treated as inherently
fixture-needing (they identify a specific, already-existing resource
instance -- a synthesized constant like "qa_widget_id" cannot work against a
real server). A body/query/header field is fixture-needing only when
resources.yaml's `bind` section explicitly names it; if bound, it always
resolves to a placeholder (config cross-validation already guarantees the
named fixture exists), so it can never itself cause a block. This is a
generic, spec-agnostic rule -- not specific to any one project's fields.
"""

from __future__ import annotations

from typing import Any, Optional

from ..config import ResourcesConfig
from ..contract import Operation, Parameter
from .model import Baseline, FieldProvenance, FieldSource
from .qa_data import QAData

_MISSING = object()
_BLOCKED = object()


class _Resolver:
    def __init__(
        self,
        operation: Operation,
        qa_data: QAData,
        resources: ResourcesConfig,
    ):
        self.operation = operation
        self.qa_data = qa_data
        self.resources = resources
        self.explicit_fields = qa_data.explicit_fields_for(operation.operation_id)
        self.provenance: dict[str, FieldProvenance] = {}
        self.blocked_reasons: list[str] = []

    # -- lookups -----------------------------------------------------------

    def _qa_value(self, field_path: str):
        op_id = self.operation.operation_id
        env_fields = self.qa_data.env.get(op_id, {})
        if field_path in env_fields:
            return env_fields[field_path], FieldSource.ENV_DATA, f"environment data: {self.qa_data.env_label}"
        common_fields = self.qa_data.common.get(op_id, {})
        if field_path in common_fields:
            return (
                common_fields[field_path],
                FieldSource.QA_DATA,
                f"QA data: {self.qa_data.common_label}",
            )
        return _MISSING

    def _field_name(self, field_path: str) -> str:
        return field_path.rsplit(".", 1)[-1]

    @staticmethod
    def _location_of(field_path: str) -> str:
        head = field_path.split(".", 1)[0]
        return head if head in ("path", "query", "header") else "body"

    # -- the core recursive resolver -----------------------------------------

    def resolve(
        self,
        field_path: str,
        schema: dict[str, Any],
        is_path_param: bool = False,
        is_required: bool = True,
    ):
        """Returns (value, FieldProvenance) or None if this field is BLOCKED."""
        location = self._location_of(field_path)

        def prov(source: FieldSource, origin: str, value: Any) -> FieldProvenance:
            return FieldProvenance(
                source, origin, value, required=is_required, schema=schema, location=location
            )

        qa_hit = self._qa_value(field_path)
        if qa_hit is not _MISSING:
            value, source, origin = qa_hit
            return value, prov(source, origin, value)

        needs_fixture = is_path_param or self.resources.resolve_binding(
            self.operation.operation_id, field_path
        ) is not None
        if needs_fixture:
            fixture_name = self.resources.resolve_binding(self.operation.operation_id, field_path)
            if fixture_name is not None:
                placeholder = f"<fixture:{fixture_name}>"
                return placeholder, prov(
                    FieldSource.FIXTURE, f"resource fixture: {fixture_name}", placeholder
                )
            if is_path_param:
                self.blocked_reasons.append(
                    f"{field_path} needs a bound fixture -- none configured in resources.yaml"
                )
                return None

        example_hit = self._example_from_schema(schema)
        if example_hit is not _MISSING:
            return example_hit, prov(FieldSource.SPEC_EXAMPLE, "spec example", example_hit)

        if "default" in schema:
            value = schema["default"]
            return value, prov(FieldSource.SPEC_DEFAULT, "spec default", value)
        enum_values = schema.get("enum")
        if enum_values:
            value = enum_values[0]
            return value, prov(FieldSource.SPEC_DEFAULT, "spec enum (first value)", value)

        return self._constant(field_path, schema, is_required)

    def _example_from_schema(self, schema: dict[str, Any]):
        if "example" in schema:
            return schema["example"]
        examples = schema.get("examples")
        if isinstance(examples, list) and examples:
            return examples[0]
        if isinstance(examples, dict) and examples:
            first = next(iter(examples.values()))
            if isinstance(first, dict) and "value" in first:
                return first["value"]
            return first
        return _MISSING

    # -- category 6: fixed constants per type/format ------------------------

    def _constant(self, field_path: str, schema: dict[str, Any], is_required: bool):
        location = self._location_of(field_path)

        def prov(origin: str, value: Any) -> FieldProvenance:
            return FieldProvenance(
                FieldSource.CONSTANT, origin, value, required=is_required, schema=schema, location=location
            )

        schema_type = schema.get("type")
        if isinstance(schema_type, list):
            non_null = [t for t in schema_type if t != "null"]
            schema_type = non_null[0] if non_null else (schema_type[0] if schema_type else None)

        if schema_type is None:
            for branch_key in ("anyOf", "oneOf"):
                branches = schema.get(branch_key)
                if branches:
                    inner = self.resolve(field_path, branches[0], is_required=is_required)
                    if inner is None:
                        return None
                    value, inner_prov = inner
                    # Keep the ORIGINAL anyOf/oneOf schema on the provenance (not the
                    # chosen branch's) -- G2 needs to see it to skip unconstrained
                    # alternatives; only the resolved value comes from the branch.
                    return value, FieldProvenance(
                        inner_prov.source,
                        inner_prov.origin,
                        value,
                        required=is_required,
                        schema=schema,
                        location=location,
                    )
            schema_type = "string"

        if schema_type == "string":
            fmt = schema.get("format")
            if fmt == "date-time":
                value = "2026-01-01T00:00:00Z"
                origin = "constant: date-time default"
            elif fmt == "date":
                value = "2026-01-01"
                origin = "constant: date default"
            else:
                value = f"qa_{self._field_name(field_path)}"
                origin = "constant: string default"
            return value, prov(origin, value)

        if schema_type == "integer":
            value = 1
            return value, prov("constant: integer default", value)

        if schema_type == "number":
            value = 1.0
            return value, prov("constant: number default", value)

        if schema_type == "boolean":
            value = True
            return value, prov("constant: boolean default", value)

        if schema_type == "array":
            items_schema = schema.get("items", {})
            item_result = self.resolve(f"{field_path}[]", items_schema, is_required=True)
            if item_result is None:
                return None
            item_value, _item_prov = item_result
            value = [item_value]
            return value, prov("constant: array default (1 item)", value)

        if schema_type == "object":
            obj_value = {}
            required = schema.get("required", []) or []
            properties = schema.get("properties", {}) or {}
            for prop_name in properties:
                child_path = f"{field_path}.{prop_name}"
                prop_required = prop_name in required
                included = prop_required or child_path in self.explicit_fields
                if not included:
                    continue
                child_schema = properties[prop_name]
                child_result = self.resolve(child_path, child_schema, is_required=prop_required)
                if child_result is None:
                    return None  # a nested block short-circuits this object
                child_value, child_prov = child_result
                obj_value[prop_name] = child_value
                self.provenance[child_path] = child_prov
            return obj_value, prov("constant: object default (required fields)", obj_value)

        # Unknown/unsupported type keyword -- fall back to a string constant.
        value = f"qa_{self._field_name(field_path)}"
        return value, prov("constant: string default", value)

    # -- top-level assembly --------------------------------------------------

    def _resolve_and_record(
        self,
        field_path: str,
        schema: dict[str, Any],
        is_path_param: bool = False,
        is_required: bool = True,
    ):
        result = self.resolve(field_path, schema, is_path_param=is_path_param, is_required=is_required)
        if result is None:
            return _BLOCKED
        value, prov = result
        self.provenance[field_path] = prov
        return value

    def build_parameters(self, params: tuple[Parameter, ...], location: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for p in params:
            included = p.required or location == "path" or p.field_path in self.explicit_fields
            if not included:
                continue
            value = self._resolve_and_record(
                p.field_path, p.schema, is_path_param=(location == "path"), is_required=p.required
            )
            if value is _BLOCKED:
                continue  # keep resolving other fields; the baseline is blocked regardless
            out[p.name] = value
        return out

    def build_body(self) -> tuple[Any, bool]:
        if self.operation.request_body_schema is None:
            return None, False
        result = self._resolve_and_record(
            "body",
            self.operation.request_body_schema,
            is_path_param=False,
            is_required=self.operation.request_body_required,
        )
        if result is _BLOCKED:
            return None, True
        return result, True


def build_baseline(
    operation: Operation,
    qa_data: QAData,
    resources: ResourcesConfig,
) -> Baseline:
    resolver = _Resolver(operation, qa_data, resources)

    path_values = resolver.build_parameters(operation.path_parameters, "path")
    query_values = resolver.build_parameters(operation.query_parameters, "query")
    header_values = resolver.build_parameters(operation.header_parameters, "header")
    body_value, has_body = resolver.build_body()

    return Baseline(
        operation_id=operation.operation_id,
        path=path_values,
        query=query_values,
        headers=header_values,
        body=body_value,
        has_body=has_body,
        provenance=resolver.provenance,
        blocked_reasons=resolver.blocked_reasons,
    )
