"""G2 -- Boundaries: min-1/min/max/max+1 for every constrained body or query
field. In range -> the happy status; out of range -> validation_error_status.

Only `minimum`/`maximum` (numeric), `minLength`/`maxLength` (string) and
`minItems`/`maxItems` (array) are covered, per the locked rule -- and only on
body/query fields (not path/header). A field whose own schema carries none of
these but is an `anyOf`/`oneOf` branch (any value is valid there) is skipped
and the skip is recorded, since boundary-testing it would be meaningless.
"""

from __future__ import annotations

from typing import Any, Optional

from ..baseline import Baseline
from ..baseline.builder import MAX_GENERATED_ITEMS, MAX_GENERATED_STRING
from ..baseline.validity import schema_errors
from ..contract import Operation
from .model import RuleResult, SkipRecord, TestDefinition, expectation_metadata
from .request_ops import assert_single_fault, baseline_to_request, get_at, set_at

_NUMERIC_STEP = {"integer": 1, "number": 0.01}


def _numeric_edges(schema: dict[str, Any]) -> Optional[list[tuple[str, Any, bool]]]:
    """Returns [(edge_name, value, in_range), ...] for minimum/maximum, if present."""
    minimum = schema.get("minimum")
    maximum = schema.get("maximum")
    # OpenAPI 3.0 marks a bound exclusive with a boolean beside it, 3.1 with a
    # numeric exclusiveMinimum/Maximum. The bound value itself is then INVALID
    # and one step inside it is the first valid value.
    exclusive_min = minimum is not None and schema.get("exclusiveMinimum") is True
    exclusive_max = maximum is not None and schema.get("exclusiveMaximum") is True
    if isinstance(schema.get("exclusiveMinimum"), (int, float)) and not isinstance(schema.get("exclusiveMinimum"), bool):
        minimum, exclusive_min = schema["exclusiveMinimum"], True
    if isinstance(schema.get("exclusiveMaximum"), (int, float)) and not isinstance(schema.get("exclusiveMaximum"), bool):
        maximum, exclusive_max = schema["exclusiveMaximum"], True
    if minimum is None and maximum is None:
        return None
    schema_type = schema.get("type")
    if isinstance(schema_type, list):  # 3.1 `type: [number, "null"]`
        schema_type = next((t for t in schema_type if t != "null"), None)
    step = _NUMERIC_STEP.get(schema_type, 1)
    multiple = schema.get("multipleOf")
    if isinstance(multiple, (int, float)) and not isinstance(multiple, bool) and multiple > 0:
        step = multiple

    def moved(value: Any, delta: Any) -> Any:
        result = value + delta
        return round(result, 2) if schema_type == "number" else result

    edges: list[tuple[str, Any, bool]] = []
    if minimum is not None:
        if exclusive_min:
            edges.append(("below_min", minimum, False))
            edges.append(("at_min", moved(minimum, step), True))
        else:
            edges.append(("below_min", moved(minimum, -step), False))
            edges.append(("at_min", minimum, True))
    if maximum is not None:
        if exclusive_max:
            edges.append(("at_max", moved(maximum, -step), True))
            edges.append(("above_max", maximum, False))
        else:
            edges.append(("at_max", maximum, True))
            edges.append(("above_max", moved(maximum, step), False))
    return edges


def _length_edges(schema: dict[str, Any], base_value: Any) -> Optional[list[tuple[str, Any, bool]]]:
    min_len = schema.get("minLength")
    max_len = schema.get("maxLength")
    if min_len is None and max_len is None:
        return None
    # A string rebuilt to an exact length cannot honour a pattern or format
    # (email, uuid, date...), so an "in range" edge would be rejected for the
    # wrong reason. The out-of-range edges stay meaningful: they are invalid
    # either way.
    shaped = bool(schema.get("pattern") or schema.get("format") or schema.get("enum"))
    edges = []
    if min_len is not None and _affordable(min_len, MAX_GENERATED_STRING):
        if min_len > 0:
            edges.append(("below_min", _string_of_length(min_len - 1, base_value), False))
        if not shaped:
            edges.append(("at_min", _string_of_length(min_len, base_value), True))
    if max_len is not None and _affordable(max_len, MAX_GENERATED_STRING - 1):
        if not shaped:
            edges.append(("at_max", _string_of_length(max_len, base_value), True))
        edges.append(("above_max", _string_of_length(max_len + 1, base_value), False))
    return edges or None


def _items_edges(schema: dict[str, Any], base_value: Any) -> Optional[list[tuple[str, Any, bool]]]:
    min_items = schema.get("minItems")
    max_items = schema.get("maxItems")
    if min_items is None and max_items is None:
        return None
    edges = []
    # Repeating one item cannot satisfy uniqueItems for more than one element,
    # so an in-range edge that needs 2+ items would be an invalid "valid" case.
    unique = schema.get("uniqueItems") is True
    if min_items is not None and _affordable(min_items, MAX_GENERATED_ITEMS):
        if min_items > 0:
            edges.append(("below_min", _resize_array(base_value, min_items - 1), False))
        if not (unique and min_items > 1):
            edges.append(("at_min", _resize_array(base_value, min_items), True))
    if max_items is not None and _affordable(max_items, MAX_GENERATED_ITEMS - 1):
        if not (unique and max_items > 1):
            edges.append(("at_max", _resize_array(base_value, max_items), True))
        edges.append(("above_max", _resize_array(base_value, max_items + 1), False))
    return edges or None


def _affordable(size: Any, limit: int) -> bool:
    """False for a bound too large to materialise (see baseline.builder)."""
    return isinstance(size, int) and not isinstance(size, bool) and size <= limit


def _string_of_length(n: int, base_value: Any) -> str:
    if n <= 0:
        return ""
    seed = base_value if isinstance(base_value, str) and base_value else "qa"
    filler = (seed * (n // max(len(seed), 1) + 1))[:n]
    return filler


def _resize_array(base_value: Any, n: int) -> list[Any]:
    if n <= 0:
        return []
    item = base_value[0] if isinstance(base_value, list) and base_value else "qa_item"
    return [item] * n


def _is_unconstrained_alternative(schema: dict[str, Any]) -> bool:
    has_constraint = any(
        key in schema
        for key in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems")
    )
    return not has_constraint and ("anyOf" in schema or "oneOf" in schema)


def generate(operation: Operation, baseline: Baseline, validation_error_status: int) -> RuleResult:
    result = RuleResult()

    if baseline.blocked:
        return result

    happy_statuses = operation.success_statuses
    happy_status = int(happy_statuses[0]) if len(happy_statuses) == 1 else None
    base_request = baseline_to_request(baseline)

    for field_path in baseline.field_paths():
        prov = baseline.provenance[field_path]
        if prov.location not in ("query", "body"):  # not path/header/cookie
            continue
        if "[]" in field_path:
            continue  # boundary-test the array itself (minItems/maxItems), not a synthetic item path

        schema = prov.schema
        if _is_unconstrained_alternative(schema):
            result.skips.append(
                SkipRecord(
                    rule="G2",
                    operation_id=operation.operation_id,
                    field=field_path,
                    reason="unconstrained anyOf/oneOf branch -- any value is valid, boundary testing is meaningless",
                )
            )
            continue

        edges = (
            _numeric_edges(schema)
            or _length_edges(schema, prov.value)
            or _items_edges(schema, prov.value)
        )
        if edges is None:
            continue  # not a constrained field -- not a G2 candidate at all

        for edge_name, edge_value, in_range in edges:
            # An edge is only a justified expectation if the schema as a whole
            # agrees with it: an in-range value that breaks multipleOf/type,
            # or an "out of range" one the schema still accepts, would be a
            # false failure rather than a finding.
            try:
                accepted = not schema_errors(edge_value, schema)
            except Exception:  # an unvalidatable schema: keep the declared edge
                accepted = in_range
            if accepted != in_range:
                result.skips.append(
                    SkipRecord(
                        rule="G2",
                        operation_id=operation.operation_id,
                        field=field_path,
                        reason=f"edge {edge_name}: the generated value "
                        f"{'violates' if in_range else 'still satisfies'} the field's full schema",
                    )
                )
                continue
            modified_request = set_at(base_request, field_path, edge_value)
            assert_single_fault(base_request, modified_request, field_path)
            expected_status = happy_status if in_range else validation_error_status
            if expected_status is None:
                # No single declared happy status to fall back on for an
                # in-range edge (mirrors G1's own multi-2xx skip condition).
                result.skips.append(
                    SkipRecord(
                        rule="G2",
                        operation_id=operation.operation_id,
                        field=field_path,
                        reason=f"edge {edge_name}: operation has no single declared 2xx to expect",
                    )
                )
                continue
            result.tests.append(
                TestDefinition(
                    test_id=f"{operation.operation_id}.boundary.{field_path}.{edge_name}",
                    operation_id=operation.operation_id,
                    rule="G2",
                    request=modified_request,
                    expected_status=expected_status,
                    metadata={
                        "field": field_path,
                        "edge": edge_name,
                        **expectation_metadata(
                            "declared" if str(expected_status) in operation.responses else "inferred",
                            (
                                f"declared HTTP {expected_status} response"
                                if str(expected_status) in operation.responses
                                else f"project validation_error_status={expected_status}; status is not declared by this operation"
                            ),
                        ),
                    },
                )
            )

    return result
