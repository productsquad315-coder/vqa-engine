"""G6 -- Invalid value: a field that's PRESENT but wrong, not missing.

G3 already covers "this required field is absent." This rule covers what
G3 structurally cannot: a field that IS present, with a value the schema
says is invalid -- wrong JSON type, an enum member that doesn't exist, an
explicit null where none is allowed, or (for a string with no length
floor) an empty string. It exists because testing only "missing" never
tests "present but invalid."

Scope: query/header/body fields, never path (changing a path param's type
changes the route, not the request body's validity) and never a synthetic
array-item path ("field[]").

Four independent variants per field, each its own test (never combined --
this rule keeps G2/G3's single-fault guarantee):
  wrong_type    -- every field with a definite scalar `type` gets one
                   value of a different type (fixed table, not random)
  invalid_enum  -- every field with a non-empty `enum` gets one sentinel
                   value guaranteed absent from it
  null          -- every field NOT already explicitly nullable gets an
                   explicit JSON null
  empty         -- every STRING field with no `minLength` (or minLength 0)
                   gets "" -- skipped when minLength > 0 on a baseline
                   field, since G2's below_min edge already exercises that
                   territory. IMPORTANT: an empty string is schema-VALID
                   when minLength isn't set (JSON Schema defaults minLength
                   to 0), so this expects the HAPPY status, not rejection.
                   Skipped for enum fields ("" isn't a member; invalid_enum
                   covers it).

A fifth variant, "omitted", only makes sense for a field that's genuinely
OPTIONAL (present in the baseline only because QA data supplied it) --
omitting a REQUIRED field is G3's job, not this rule's; generating it here
too would produce a near-duplicate test. For an optional field, omitting
it is expected to SUCCEED (the happy status), which is the opposite
expectation from the other four variants here.

Optional fields the baseline never includes (an optional query parameter,
or an optional property of an object the baseline does include) are tested
too: each gets wrong_type / invalid_enum / null / empty with the field ADDED
to the baseline -- still exactly one change, so still single-fault. Without
this, an API that silently accepts a wrong-typed optional parameter would
never be noticed, since the baseline only carries required fields. Header
parameters are deliberately excluded here: header values are strings on the
wire (a "wrong type" is meaningless) and an optional header is often really
the auth key, so overriding it would produce a 401, not a validation test.

Wire-level honesty applies to ALL query/header fields, optional or not: a
string-typed query value can't be the "wrong type" (everything on a query
string is text), and null can't be expressed there, so those two variants
are skipped (and recorded) for query/header locations.
"""

from __future__ import annotations

from typing import Any, Optional

from ..baseline import Baseline
from ..baseline.builder import merge_all_of
from ..baseline.validity import contradicts_contract
from ..contract import Operation
from .model import RuleResult, SkipRecord, TestDefinition, expectation_metadata
from .request_ops import assert_single_fault, baseline_to_request, remove_at, set_at

_WRONG_TYPE_VALUE: dict[str, Any] = {
    "string": 12345,
    "integer": "not_an_integer",
    "number": "not_a_number",
    "boolean": "not_a_boolean",
    "array": "not_an_array",
    "object": "not_an_object",
}
_INVALID_ENUM_SENTINEL = "__not_a_valid_enum_value__"


def _effective_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Collapses `anyOf/oneOf: [T, {type: null}]` -- how specs spell an
    optional nullable field -- down to T, so type/enum checks see the real
    type. Anything with more than one non-null branch stays as-is (genuinely
    ambiguous: no single "wrong type")."""
    if schema.get("type") is not None:
        return schema
    branches = schema.get("anyOf") or schema.get("oneOf")
    if not branches:
        return schema
    non_null = [b for b in branches if isinstance(b, dict) and b.get("type") != "null"]
    if len(non_null) == 1:
        return {**{k: v for k, v in schema.items() if k not in ("anyOf", "oneOf")}, **non_null[0]}
    return schema


def _is_nullable(schema: dict[str, Any]) -> bool:
    if schema.get("nullable") is True:
        return True
    schema_type = schema.get("type")
    if isinstance(schema_type, list) and "null" in schema_type:
        return True
    if (isinstance(schema.get("enum"), list) and None in schema["enum"]) or ("const" in schema and schema["const"] is None):
        return True
    branches = schema.get("anyOf") or schema.get("oneOf") or []
    return any(isinstance(b, dict) and (b.get("type") == "null" or _is_nullable(b)) for b in branches)


def _skip(result: RuleResult, operation_id: str, field_path: str, variant: str, reason: str) -> None:
    result.skips.append(SkipRecord(rule="G6", operation_id=operation_id, field=f"{field_path}.{variant}", reason=reason))


def _add_test(
    result: RuleResult,
    operation: Operation,
    field_path: str,
    variant: str,
    modified_request: dict[str, Any],
    base_request: dict[str, Any],
    expected_status: int,
    optional: bool = False,
) -> None:
    assert_single_fault(base_request, modified_request, field_path)
    if contradicts_contract(operation, modified_request, expect_valid=expected_status < 300):
        _skip(
            result, operation.operation_id, field_path, variant,
            "the contract "
            + ("rejects" if expected_status < 300 else "accepts")
            + " this value, so the expected status would not follow from the spec",
        )
        return
    declared = str(expected_status) in operation.responses
    metadata: dict[str, Any] = {
        "field": field_path,
        "variant": variant,
        **expectation_metadata(
            "declared" if declared else "inferred",
            (
                f"declared HTTP {expected_status} response"
                if declared
                else f"project validation_error_status={expected_status}; status is not declared by this operation"
            ),
        ),
    }
    if optional:
        metadata["optional"] = True
    result.tests.append(
        TestDefinition(
            test_id=f"{operation.operation_id}.invalid.{field_path}.{variant}",
            operation_id=operation.operation_id,
            rule="G6",
            request=modified_request,
            expected_status=expected_status,
            metadata=metadata,
        )
    )


def _walk_body_for_optionals(
    schema: dict[str, Any], prefix: str, present: set[str], out: list[tuple[str, str, dict[str, Any]]]
) -> None:
    schema = _effective_schema(merge_all_of(schema))
    if schema.get("type") != "object":
        return
    required = set(schema.get("required") or [])
    for name, prop in (schema.get("properties") or {}).items():
        path = f"{prefix}.{name}"
        if path in present:
            _walk_body_for_optionals(prop, path, present, out)
        elif name not in required and merge_all_of(prop).get("readOnly") is not True:
            # readOnly properties are server-assigned; a "wrong" value there
            # is ignored by many servers, so it is not a validation probe.
            out.append((path, "body", prop))


def _optional_candidates(operation: Operation, baseline: Baseline) -> list[tuple[str, str, dict[str, Any]]]:
    """(field_path, location, schema) for optional query params and optional
    body properties the baseline doesn't carry. Optional properties are only
    reachable when their parent object IS in the baseline (we can't add a
    child to an object that isn't there without a second change)."""
    present = set(baseline.provenance)
    out: list[tuple[str, str, dict[str, Any]]] = []
    for param in operation.query_parameters:
        path = f"query.{param.name}"
        if path not in present and not param.required:
            out.append((path, "query", param.schema))
    if operation.request_body_schema is not None and "body" in present:
        _walk_body_for_optionals(operation.request_body_schema, "body", present, out)
    return out


def _emit_variants(
    result: RuleResult,
    operation: Operation,
    field_path: str,
    location: str,
    raw_schema: dict[str, Any],
    base_request: dict[str, Any],
    happy_status: Optional[int],
    validation_error_status: int,
    optional: bool,
) -> None:
    schema = _effective_schema(raw_schema)
    schema_type = schema.get("type")
    # Form-encoded bodies are text on the wire as well: 12345 for a string
    # field is just "12345", and null has no representation.
    on_the_wire_as_text = location in ("query", "header", "cookie") or (
        location == "body"
        and (operation.request_body_content_type or "").startswith(("application/x-www-form-urlencoded", "multipart/"))
    )
    enum_values = schema.get("enum")
    item_enum_values = (schema.get("items") or {}).get("enum") if schema_type == "array" else None

    # -- wrong_type ------------------------------------------------------
    if on_the_wire_as_text and isinstance(schema_type, str) and schema_type in {"string", "array"}:
        _skip(
            result, operation.operation_id, field_path, "wrong_type",
            f"{location} values are serialized as text on the wire -- a reliable different JSON type cannot be expressed",
        )
    elif (
        location == "query"
        and isinstance(schema_type, str)
        and schema_type in _WRONG_TYPE_VALUE
        and str(validation_error_status) not in operation.responses
    ):
        _skip(
            result, operation.operation_id, field_path, "wrong_type",
            f"the contract does not declare {validation_error_status} for this operation; "
            "query parsers may legally coerce text, so rejection is not a trusted expectation",
        )
    elif isinstance(schema_type, str) and schema_type in _WRONG_TYPE_VALUE:
        modified = set_at(base_request, field_path, _WRONG_TYPE_VALUE[schema_type])
        _add_test(result, operation, field_path, "wrong_type", modified, base_request, validation_error_status, optional)
    else:
        _skip(
            result, operation.operation_id, field_path, "wrong_type",
            "field type is a union, unspecified, or has no distinct wrong-type value defined -- skipped",
        )

    # -- invalid_enum ----------------------------------------------------
    if enum_values:
        modified = set_at(base_request, field_path, _INVALID_ENUM_SENTINEL)
        _add_test(result, operation, field_path, "invalid_enum", modified, base_request, validation_error_status, optional)
    elif item_enum_values:
        modified = set_at(base_request, field_path, [_INVALID_ENUM_SENTINEL])
        _add_test(result, operation, field_path, "invalid_enum", modified, base_request, validation_error_status, optional)

    # -- null --------------------------------------------------------------
    if on_the_wire_as_text:
        _skip(result, operation.operation_id, field_path, "null", f"null can't be expressed in a {location} value")
    elif _is_nullable(raw_schema):
        _skip(result, operation.operation_id, field_path, "null", "field schema explicitly allows null -- not invalid")
    else:
        modified = set_at(base_request, field_path, None)
        _add_test(result, operation, field_path, "null", modified, base_request, validation_error_status, optional)

    # -- empty (string fields) ---------------------------------------------
    # "" is schema-VALID with no minLength (JSON Schema defaults it to 0), so
    # that case expects the happy status. With minLength > 0 it IS invalid:
    # for a baseline field G2's below_min already covers that; an optional
    # field has no G2 coverage, so there it's tested here, expecting rejection.
    if schema_type == "string":
        min_length = schema.get("minLength")
        if enum_values:
            _skip(
                result, operation.operation_id, field_path, "empty",
                "field has an enum, so an empty string isn't a valid member -- the invalid_enum variant covers this",
            )
        elif min_length and not optional:
            _skip(
                result, operation.operation_id, field_path, "empty",
                f"minLength={min_length} is set -- G2's below_min edge already covers this territory",
            )
        elif min_length:
            modified = set_at(base_request, field_path, "")
            _add_test(result, operation, field_path, "empty", modified, base_request, validation_error_status, optional)
        elif schema.get("pattern") or schema.get("format"):
            _skip(
                result, operation.operation_id, field_path, "empty",
                "a pattern or format is set, so an empty string is probably invalid -- the happy expectation would be a guess",
            )
        elif happy_status is None:
            _skip(
                result, operation.operation_id, field_path, "empty",
                "operation has no single declared 2xx to expect",
            )
        else:
            modified = set_at(base_request, field_path, "")
            _add_test(result, operation, field_path, "empty", modified, base_request, happy_status, optional)


def generate(operation: Operation, baseline: Baseline, validation_error_status: int) -> RuleResult:
    result = RuleResult()

    if baseline.blocked:
        return result

    happy_statuses = operation.success_statuses
    happy_status: Optional[int] = int(happy_statuses[0]) if len(happy_statuses) == 1 else None
    base_request = baseline_to_request(baseline)

    for field_path in baseline.field_paths():
        prov = baseline.provenance[field_path]
        if prov.location not in ("query", "header", "cookie", "body"):
            continue
        if "[]" in field_path:
            continue  # synthetic array-item path -- not an independently invalid-able field

        _emit_variants(
            result, operation, field_path, prov.location, prov.schema, base_request,
            happy_status, validation_error_status, optional=False,
        )

        # -- omitted (optional fields only -- required is G3's job) --------
        if not prov.required:
            if happy_status is None:
                _skip(
                    result, operation.operation_id, field_path, "omitted",
                    "operation has no single declared 2xx to expect",
                )
            else:
                modified = remove_at(base_request, field_path)
                _add_test(result, operation, field_path, "omitted", modified, base_request, happy_status)

    for field_path, location, schema in _optional_candidates(operation, baseline):
        _emit_variants(
            result, operation, field_path, location, schema, base_request,
            happy_status, validation_error_status, optional=True,
        )

    return result
