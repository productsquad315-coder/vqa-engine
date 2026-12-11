"""G10 -- Documented-example replay: every `example`/`examples` value the
spec itself attaches to a request AND its paired 2xx response is replayed
verbatim as one test -- send the documented request, assert the documented
response. A mismatch here is a defect in the docs OR the implementation;
this rule doesn't guess which, it just surfaces both possibilities.

Needs nothing from the QA engineer -- pure spec mining, the same examples
`qa describe` already reads and the baseline builder already privileges
(value-precedence step 4). Requires NO baseline merging: the whole point
is replaying exactly what's documented, not a QA-data-enriched version of
it -- an incomplete example (missing a required field) is surfaced as a
Blocked result naming the missing field, never silently patched over.

Because the replay produces a plain {status, body} expectation, this rides
the SAME execution path G1/G2/G3/G6 already use (_run_single_call in
execution/runner.py) via metadata["expect"] -- no new "kind" dispatch
needed, unlike G7/G8/G9.
"""

from __future__ import annotations

from typing import Any, Optional

from ..contract import Operation
from .model import RuleResult, SkipRecord, TestDefinition, expectation_metadata


def _example_value(schema: dict[str, Any]) -> Optional[Any]:
    if "example" in schema:
        return schema["example"]
    examples = schema.get("examples")
    if isinstance(examples, list) and examples:
        return examples[0]
    if isinstance(examples, dict) and examples:
        # OpenAPI 3.1's {name: {"value": ...}} examples map.
        first = next(iter(examples.values()))
        if isinstance(first, dict) and "value" in first:
            return first["value"]
    return None


def _missing_required_fields(schema: dict[str, Any], example: Any, prefix: str = "") -> list[str]:
    if schema.get("type") != "object":
        return []
    required = schema.get("required", []) or []
    properties = schema.get("properties", {}) or {}
    example_dict = example if isinstance(example, dict) else {}
    missing: list[str] = []
    for field in required:
        path = f"{prefix}.{field}" if prefix else field
        if field not in example_dict:
            missing.append(path)
        else:
            missing.extend(_missing_required_fields(properties.get(field, {}), example_dict[field], path))
    return missing


def generate(operation: Operation) -> RuleResult:
    result = RuleResult()

    happy_statuses = operation.success_statuses
    if len(happy_statuses) != 1:
        result.skips.append(
            SkipRecord(
                rule="G10",
                operation_id=operation.operation_id,
                field=None,
                reason="operation has no single declared 2xx to expect",
            )
        )
        return result
    happy_status = happy_statuses[0]

    response_spec = operation.responses.get(happy_status)
    response_example = _example_value(response_spec.schema) if response_spec and response_spec.schema else None
    if response_example is None:
        result.skips.append(
            SkipRecord(
                rule="G10",
                operation_id=operation.operation_id,
                field=None,
                reason=f"no documented example for the {happy_status} response",
            )
        )
        return result

    path_values: dict[str, Any] = {}
    missing_path_examples: list[str] = []
    for p in operation.path_parameters:
        example = _example_value(p.schema)
        if example is None:
            missing_path_examples.append(p.name)
        else:
            path_values[p.name] = example
    if missing_path_examples:
        result.skips.append(
            SkipRecord(
                rule="G10",
                operation_id=operation.operation_id,
                field=None,
                reason=(
                    f"path parameter(s) {missing_path_examples} have no documented example -- "
                    f"can't safely route the replay"
                ),
            )
        )
        return result

    query_values = {p.name: v for p in operation.query_parameters if (v := _example_value(p.schema)) is not None}
    header_values = {p.name: v for p in operation.header_parameters if (v := _example_value(p.schema)) is not None}
    cookie_values = {p.name: v for p in operation.cookie_parameters if (v := _example_value(p.schema)) is not None}

    unexemplified = [
        f"{p.location}.{p.name}"
        for p in (*operation.query_parameters, *operation.header_parameters, *operation.cookie_parameters)
        if p.required and p.name not in {"query": query_values, "header": header_values, "cookie": cookie_values}[p.location]
    ]
    if unexemplified:
        result.skips.append(
            SkipRecord(
                rule="G10",
                operation_id=operation.operation_id,
                field=None,
                reason=f"required parameter(s) {unexemplified} have no documented example -- the replay would omit them",
            )
        )
        return result

    body_value = None
    blocked_reason: Optional[str] = None
    if operation.request_body_schema is not None:
        body_example = _example_value(operation.request_body_schema)
        if body_example is None:
            if operation.request_body_required:
                result.skips.append(
                    SkipRecord(
                        rule="G10",
                        operation_id=operation.operation_id,
                        field=None,
                        reason="request body is required but has no documented example",
                    )
                )
                return result
        else:
            body_value = body_example
            missing = _missing_required_fields(operation.request_body_schema, body_example)
            if missing:
                blocked_reason = f"documented request example is missing required field(s): {', '.join(missing)}"

    request = {"path": path_values, "query": query_values, "headers": header_values, "body": body_value}
    if cookie_values:
        request["cookies"] = cookie_values
    expect_body = response_example if isinstance(response_example, dict) else {}

    result.tests.append(
        TestDefinition(
            test_id=f"{operation.operation_id}.doc_example",
            operation_id=operation.operation_id,
            rule="G10",
            request=request,
            expected_status=int(happy_status),
            blocked=blocked_reason is not None,
            blocked_reason=blocked_reason,
            metadata={
                "expect": {"status": int(happy_status), "body": expect_body},
                **expectation_metadata("declared", "request and response examples declared by the API contract"),
            },
        )
    )
    return result
