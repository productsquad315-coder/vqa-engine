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

import copy
from typing import Any, Optional

from ..config import ResourcesConfig
from ..contract import Operation, Parameter
from .model import Baseline, FieldProvenance, FieldSource
from .qa_data import QAData
from .validity import schema_errors

_MISSING = object()
_BLOCKED = object()

# A schema can ask for a string of 2**31 characters or an array of a billion
# items (minLength/minItems/maxLength/maxItems); generating one would exhaust
# memory. Values past these sizes are never built: the baseline stays short, the
# local validity check then reports the unmet bound, and the test is blocked
# with that reason (boundary edges that would need the huge value are skipped).
MAX_GENERATED_STRING = 100_000
MAX_GENERATED_ITEMS = 10_000

# Values that satisfy the named string format; anything not listed falls back
# to the plain "qa_<field>" string.
_FORMAT_CONSTANTS = {
    "date-time": "2026-01-01T00:00:00Z",
    "date": "2026-01-01",
    "time": "00:00:00Z",
    "email": "qa@example.com",
    "uuid": "00000000-0000-4000-8000-000000000001",
    "uri": "https://example.com/qa",
    "url": "https://example.com/qa",
    "hostname": "example.com",
    "ipv4": "192.0.2.1",
    "ipv6": "2001:db8::1",
    "byte": "cWE=",
}


_TIGHTEN_UP = ("minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties")
_TIGHTEN_DOWN = ("maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties")


def _accepts(schema: dict[str, Any], value: Any) -> bool:
    """Whether a candidate is locally valid for this schema.

    Examples and defaults are useful hints, not guarantees: real-world specs
    sometimes leave an old example behind after adding a pattern, length, or
    format constraint.  A positive baseline must prefer the next usable
    source over knowingly sending that invalid hint to the API.
    """
    return not schema_errors(value, schema)


def _string_candidates(field_name: str, schema: dict[str, Any]) -> list[str]:
    """Small, deterministic candidates for an otherwise unconstrained string.

    The pool deliberately includes common pattern-friendly forms before the
    generic field-based value.  Each candidate is checked by ``_accepts`` so
    this remains correct for arbitrary JSON Schema patterns and formats rather
    than attempting to reimplement regular-expression generation.
    """
    fmt = schema.get("format")
    candidates = []
    if fmt in _FORMAT_CONSTANTS:
        candidates.append(_FORMAT_CONSTANTS[fmt])
    candidates.extend((
        f"qa_{field_name}",
        "qa",
        "QA",
        "test",
        "TEST",
        "a",
        "A",
        "0",
        "1",
    ))
    min_length = schema.get("minLength")
    max_length = schema.get("maxLength")
    adjusted: list[str] = []
    for candidate in candidates:
        if isinstance(min_length, int) and len(candidate) < min_length <= MAX_GENERATED_STRING:
            # Repeat the candidate rather than appending an arbitrary lowercase
            # suffix: ``A`` can therefore become ``AAAA`` for ``^[A-Z]+$`` and
            # ``0`` can become ``000`` for ``^[0-9]+$``.
            candidate = (candidate * ((min_length + len(candidate) - 1) // len(candidate)))[:min_length]
        if isinstance(max_length, int) and len(candidate) > max_length:
            candidate = candidate[:max_length]
        if candidate not in adjusted:
            adjusted.append(candidate)
    return adjusted


def merge_all_of(schema: Any) -> Any:
    """Flattens `allOf` (and infers a missing `type`) so the builder sees one
    schema. Without this, `allOf: [{$ref: Thing}]` -- the usual way to attach a
    description to a $ref -- has no `type` and would be built as a string."""
    if isinstance(schema, bool):
        return {}  # `true`/`false` as a schema (3.1): no constraints we can build from
    if not isinstance(schema, dict):
        return schema
    if "allOf" in schema:
        merged: dict[str, Any] = {}
        parts = [{k: v for k, v in schema.items() if k != "allOf"}, *schema["allOf"]]
        for part in parts:
            part = merge_all_of(part)
            if not isinstance(part, dict):
                continue
            for key, value in part.items():
                if key == "properties":
                    merged.setdefault("properties", {}).update(value)
                elif key == "required":
                    known = merged.setdefault("required", [])
                    known.extend(name for name in value if name not in known)
                elif key in _TIGHTEN_UP and key in merged and _is_number(value) and _is_number(merged[key]):
                    merged[key] = max(merged[key], value)  # every allOf part must hold: keep the tighter bound
                elif key in _TIGHTEN_DOWN and key in merged and _is_number(value) and _is_number(merged[key]):
                    merged[key] = min(merged[key], value)
                elif key == "enum" and "enum" in merged and isinstance(value, list):
                    merged["enum"] = [v for v in merged["enum"] if v in value]
                else:
                    merged.setdefault(key, value)
        schema = merged
    if "type" not in schema:
        if "properties" in schema:
            return {**schema, "type": "object"}
        if "items" in schema:
            return {**schema, "type": "array"}
    return schema


def _is_null_branch(branch: Any) -> bool:
    return isinstance(branch, dict) and branch.get("type") == "null"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number_for(schema: dict[str, Any], integer: bool) -> Any:
    """Smallest-effort number inside the schema's bounds (default 1)."""
    value: float = 1
    minimum, maximum = schema.get("minimum"), schema.get("maximum")
    exclusive_min, exclusive_max = schema.get("exclusiveMinimum"), schema.get("exclusiveMaximum")
    # OpenAPI 3.0 spells exclusivity as a boolean beside the bound; 3.1 as the bound itself.
    if exclusive_min is True:
        exclusive_min, minimum = minimum, None
    if exclusive_max is True:
        exclusive_max, maximum = maximum, None
    step = 1 if integer else 0.5
    if _is_number(minimum) and value < minimum:
        value = minimum
    if _is_number(exclusive_min) and value <= exclusive_min:
        value = exclusive_min + step
    if _is_number(maximum) and value > maximum:
        value = maximum
    if _is_number(exclusive_max) and value >= exclusive_max:
        value = exclusive_max - step
    multiple = schema.get("multipleOf")
    if _is_number(multiple) and multiple > 0:
        value = -(-value // multiple) * multiple  # round up to a multiple
        if not integer:
            value = round(value, 10)  # 0.1 * 3 -> 0.30000000000000004 is not a multiple of 0.1
        if _is_number(maximum) and value > maximum:
            value -= multiple
    return int(value) if integer else float(value)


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

    def _has_qa_override_beneath(self, field_path: str) -> bool:
        """True if QA data (common or env) targets a DESCENDANT of this
        field_path -- e.g. "body.firstname" beneath "body".

        Guards against two failure modes:

        1. A schema's own `example`/`default` resolves a whole object/array
           value atomically, skipping the recursive per-child resolution
           that is the ONLY place a child's own QA data is ever looked up
           (`_constant`'s object/array branches call `resolve()` again for
           each child). Without this check, QA data aimed at a field nested
           under a container that itself has an `example`/`default` is
           silently never consulted at all -- the opposite of QA data
           outranking a spec example/default.
        2. Field inclusion for an OPTIONAL container (an object property not
           in its parent's `required`, or a non-path parameter): the
           container itself is only built when something asks for it.
           "Something" must include a descendant-only QA entry too (e.g.
           `body.source.number` with no `body.source` key of its own) --
           otherwise the container, and every QA override underneath it, is
           dropped with no value, no skip, no error.
        """
        op_id = self.operation.operation_id
        prefix = f"{field_path}."
        return any(
            key.startswith(prefix)
            for fields in (self.qa_data.env.get(op_id, {}), self.qa_data.common.get(op_id, {}))
            for key in fields
        )

    def _field_name(self, field_path: str) -> str:
        # "[]" marks an array item in internal field paths; it must never
        # leak into a value that goes on the wire (e.g. "qa_tags[]").
        name = field_path.rsplit(".", 1)[-1]
        while name.endswith("[]"):
            name = name[:-2]
        return name

    @staticmethod
    def _location_of(field_path: str) -> str:
        head = field_path.split(".", 1)[0]
        return head if head in ("path", "query", "header", "cookie") else "body"

    # -- the core recursive resolver -----------------------------------------

    def resolve(
        self,
        field_path: str,
        schema: dict[str, Any],
        is_path_param: bool = False,
        is_required: bool = True,
    ):
        """Returns (value, FieldProvenance) or None if this field is BLOCKED."""
        # JSON Schema 2019+/OpenAPI 3.1 allow a bare `true`/`false` as a schema.
        schema = merge_all_of(schema if isinstance(schema, dict) else {})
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
        if (
            example_hit is not _MISSING
            and _accepts(schema, example_hit)
            and not self._has_qa_override_beneath(field_path)
        ):
            return example_hit, prov(FieldSource.SPEC_EXAMPLE, "spec example", example_hit)

        if (
            "default" in schema
            and _accepts(schema, schema["default"])
            and not self._has_qa_override_beneath(field_path)
        ):
            value = schema["default"]
            return value, prov(FieldSource.SPEC_DEFAULT, "spec default", value)
        enum_values = schema.get("enum")
        if enum_values:
            # A null member is the nullable spelling; prefer a real value.
            values = [v for v in enum_values if v is not None] + [v for v in enum_values if v is None]
            value = next((v for v in values if _accepts(schema, v)), _MISSING)
            if value is not _MISSING:
                return value, prov(FieldSource.SPEC_DEFAULT, "spec enum (first valid value)", value)
        if "const" in schema and _accepts(schema, schema["const"]):
            value = schema["const"]
            return value, prov(FieldSource.SPEC_DEFAULT, "spec const", value)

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
                    # A null branch is the nullable spelling, not a value to build.
                    branch = next((b for b in branches if not _is_null_branch(b)), branches[0])
                    inner = self.resolve(field_path, branch, is_required=is_required)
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
            value = next(
                (candidate for candidate in _string_candidates(self._field_name(field_path), schema)
                 if _accepts(schema, candidate)),
                f"qa_{self._field_name(field_path)}",
            )
            origin = f"constant: {fmt} default" if fmt in _FORMAT_CONSTANTS and value == _FORMAT_CONSTANTS[fmt] else "constant: string default"
            return value, prov(origin, value)

        if schema_type == "integer":
            value = _number_for(schema, integer=True)
            return value, prov("constant: integer default", value)

        if schema_type == "number":
            value = _number_for(schema, integer=False)
            return value, prov("constant: number default", value)

        if schema_type == "boolean":
            value = True
            return value, prov("constant: boolean default", value)

        if schema_type == "array":
            prefix = schema.get("prefixItems")
            if isinstance(prefix, list) and prefix:
                return self._tuple_array(field_path, schema, prefix, prov)
            items_schema = schema.get("items", {})
            item_result = self.resolve(f"{field_path}[]", items_schema, is_required=True)
            if item_result is None:
                return None
            item_value, _item_prov = item_result
            if schema.get("maxItems") == 0:
                return [], prov("constant: array default (0 items)", [])
            count = schema.get("minItems")
            count = count if isinstance(count, int) and 1 < count <= MAX_GENERATED_ITEMS else 1
            value = [item_value]
            item_enum = merge_all_of(items_schema).get("enum") if isinstance(items_schema, dict) else None
            for index in range(1, count):
                # uniqueItems forbids repeating the first item.
                if schema.get("uniqueItems") and isinstance(item_enum, list) and index < len(item_enum):
                    value.append(copy.deepcopy(item_enum[index]))
                elif schema.get("uniqueItems") and isinstance(item_value, str):
                    value.append(f"{item_value}_{index}")
                elif schema.get("uniqueItems") and _is_number(item_value):
                    value.append(item_value + index)
                else:
                    value.append(copy.deepcopy(item_value))
            return value, prov(f"constant: array default ({count} item{'' if count == 1 else 's'})", value)

        if schema_type == "object":
            obj_value = {}
            required = schema.get("required", []) or []
            properties = schema.get("properties", {}) or {}
            for prop_name in properties:
                child_path = f"{field_path}.{prop_name}"
                prop_required = prop_name in required
                included = (
                    prop_required
                    or child_path in self.explicit_fields
                    or self._has_qa_override_beneath(child_path)
                )
                if not included:
                    continue
                child_schema = merge_all_of(properties[prop_name])
                if child_schema.get("readOnly") is True and child_path not in self.explicit_fields:
                    continue  # server-assigned; sending it is at best ignored, at worst rejected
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

    def _tuple_array(self, field_path: str, schema: dict[str, Any], prefix: list[Any], prov):
        """OpenAPI 3.1 `prefixItems`: positional schemas, then `items` for the rest."""
        value: list[Any] = []
        for index, item_schema in enumerate(prefix):
            result = self.resolve(f"{field_path}[]", item_schema, is_required=True)
            if result is None:
                return None
            value.append(result[0])
        extra = schema.get("items", {})
        min_items = schema.get("minItems")
        while isinstance(min_items, int) and len(value) < min(min_items, MAX_GENERATED_ITEMS) and extra is not False:
            result = self.resolve(f"{field_path}[]", extra, is_required=True)
            if result is None:
                return None
            value.append(result[0])
        return value, prov(f"constant: tuple array default ({len(value)} items)", value)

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
            included = (
                p.required
                or location == "path"
                or p.field_path in self.explicit_fields
                or self._has_qa_override_beneath(p.field_path)
            )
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


SYNTHESIZED_UPLOAD_CONTENT = "vqa-upload"


def _synthesize_upload(operation: Operation, body: Any, resolver: "_Resolver") -> bool:
    """A multipart operation whose file fields are ALL optional would be sent
    as an empty multipart (Petstore uploadFile answered 415 to it). So its
    HAPPY-PATH baseline carries one deterministic file part (sent as
    `vqa-upload.txt`, text/plain). Only the baseline gets it: it is flagged
    (`Baseline.synthesized_upload`, provenance origin) so a rule that removes
    or alters the field starts from a real multipart request."""
    if operation.request_body_content_type != "multipart/form-data" or not isinstance(body, dict):
        return False
    schema = merge_all_of(operation.request_body_schema or {})
    properties = schema.get("properties") if isinstance(schema, dict) else None
    binary = [name for name, prop in (properties or {}).items()
              if isinstance(prop, dict) and prop.get("format") == "binary"]
    if not binary or any(name in body for name in binary):
        return False
    field = binary[0]
    body[field] = SYNTHESIZED_UPLOAD_CONTENT
    resolver.provenance[f"body.{field}"] = FieldProvenance(
        source=FieldSource.CONSTANT,
        origin="synthesized upload (optional file field; deterministic vqa-upload.txt)",
        value=SYNTHESIZED_UPLOAD_CONTENT,
        required=False,
        schema=properties[field],
        location="body",
    )
    return True


def build_baseline(
    operation: Operation,
    qa_data: QAData,
    resources: ResourcesConfig,
) -> Baseline:
    resolver = _Resolver(operation, qa_data, resources)

    path_values = resolver.build_parameters(operation.path_parameters, "path")
    query_values = resolver.build_parameters(operation.query_parameters, "query")
    header_values = resolver.build_parameters(operation.header_parameters, "header")
    cookie_values = resolver.build_parameters(operation.cookie_parameters, "cookie")
    body_value, has_body = resolver.build_body()
    synthesized_upload = _synthesize_upload(operation, body_value, resolver)

    return Baseline(
        operation_id=operation.operation_id,
        path=path_values,
        query=query_values,
        headers=header_values,
        cookies=cookie_values,
        body=body_value,
        has_body=has_body,
        synthesized_upload=synthesized_upload,
        provenance=resolver.provenance,
        blocked_reasons=resolver.blocked_reasons,
    )
