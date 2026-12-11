"""Generated values must satisfy the spec: constraints, allOf, readOnly, and
documented examples that live beside (not inside) the schema."""

from pathlib import Path

import yaml

from vqa.baseline import QAData, build_baseline
from vqa.baseline.validity import validate_positive_request
from vqa.config import ResourcesConfig
from vqa.contract import load_contract
from vqa.contract.model import Operation, Parameter, ResponseSpec
from vqa.contract.swagger2 import convert_swagger2_to_openapi3
from vqa.rules import boundaries, doc_example_replay, invalid_value


def _op(body=None, params=(), **kwargs):
    return Operation(
        operation_id="op", method="POST", path="/op", parameters=tuple(params),
        request_body_schema=body, request_body_required=body is not None,
        responses={"200": ResponseSpec("200")}, **kwargs,
    )


def _build(op):
    return build_baseline(op, QAData(), ResourcesConfig())


def test_constants_honour_numeric_bounds_and_exclusivity():
    body = {"type": "object", "required": ["a", "b", "c", "d"], "properties": {
        "a": {"type": "integer", "minimum": 10},
        "b": {"type": "integer", "maximum": -5},
        "c": {"type": "integer", "minimum": 3, "exclusiveMinimum": True},
        "d": {"type": "number", "exclusiveMinimum": 7, "multipleOf": 5},
    }}
    op = _op(body)
    baseline = _build(op)
    assert baseline.body["a"] == 10
    assert baseline.body["b"] == -5
    assert baseline.body["c"] == 4
    assert baseline.body["d"] % 5 == 0 and baseline.body["d"] > 7
    assert validate_positive_request(op, {"body": baseline.body}) == []


def test_constants_honour_string_format_length_and_array_size():
    body = {"type": "object", "required": ["mail", "id", "code", "tags", "short"], "properties": {
        "mail": {"type": "string", "format": "email"},
        "id": {"type": "string", "format": "uuid"},
        "code": {"type": "string", "minLength": 20},
        "short": {"type": "string", "maxLength": 3},
        "tags": {"type": "array", "minItems": 3, "uniqueItems": True, "items": {"type": "string"}},
    }}
    op = _op(body)
    baseline = _build(op)
    assert len(baseline.body["code"]) == 20
    assert len(baseline.body["short"]) == 3
    assert len(set(baseline.body["tags"])) == 3
    assert validate_positive_request(op, {"body": baseline.body}) == []


def test_invalid_example_and_default_do_not_poison_a_positive_baseline():
    """Stale documentation hints must not turn a generated happy path invalid."""
    body = {"type": "object", "required": ["from_example", "from_default"], "properties": {
        "from_example": {"type": "string", "pattern": "^[A-Z]+$", "example": "old-example"},
        "from_default": {"type": "string", "minLength": 5, "default": "old"},
    }}
    op = _op(body)
    baseline = _build(op)

    assert baseline.body["from_example"] == "QA"
    assert len(baseline.body["from_default"]) >= 5
    assert baseline.provenance["body.from_example"].source.name == "CONSTANT"
    assert baseline.provenance["body.from_default"].source.name == "CONSTANT"
    assert validate_positive_request(op, {"body": baseline.body}) == []


def test_generic_string_uses_a_deterministic_pattern_compatible_candidate():
    op = _op({"type": "object", "required": ["code"], "properties": {
        "code": {"type": "string", "pattern": "^[0-9]+$", "minLength": 3, "maxLength": 3},
    }})
    baseline = _build(op)

    assert baseline.body == {"code": "000"}
    assert validate_positive_request(op, {"body": baseline.body}) == []


def test_all_of_is_flattened_instead_of_built_as_a_string():
    body = {"allOf": [
        {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}},
        {"properties": {"age": {"type": "integer"}}, "required": ["age"]},
    ]}
    baseline = _build(_op(body))
    assert baseline.body == {"name": "qa_name", "age": 1}


def test_read_only_properties_are_not_sent():
    body = {"type": "object", "required": ["id", "name"], "properties": {
        "id": {"type": "integer", "readOnly": True},
        "name": {"type": "string"},
    }}
    baseline = _build(_op(body))
    assert baseline.body == {"name": "qa_name"}


def test_invalid_value_does_not_probe_optional_read_only_property():
    body = {"type": "object", "required": ["name"], "properties": {
        "name": {"type": "string"}, "id": {"type": "integer", "readOnly": True},
    }}
    op = _op(body)
    result = invalid_value.generate(op, _build(op), 422)
    assert not [t for t in result.tests if "body.id" in t.test_id]


def test_g6_empty_string_is_not_expected_valid_for_formatted_field():
    body = {"type": "object", "required": ["mail"], "properties": {"mail": {"type": "string", "format": "email"}}}
    op = _op(body)
    result = invalid_value.generate(op, _build(op), 422)
    assert not [t for t in result.tests if t.test_id.endswith("body.mail.empty")]


def test_g2_exclusive_bound_is_never_expected_valid():
    body = {"type": "object", "required": ["n"], "properties": {
        "n": {"type": "integer", "minimum": 5, "exclusiveMinimum": True, "maximum": 9},
    }}
    op = _op(body)
    tests = {t.metadata["edge"]: t for t in boundaries.generate(op, _build(op), 422).tests}
    assert tests["below_min"].request["body"]["n"] == 5 and tests["below_min"].expected_status == 422
    assert tests["at_min"].request["body"]["n"] == 6 and tests["at_min"].expected_status == 200


def test_g2_pattern_string_gets_no_valid_length_edge():
    body = {"type": "object", "required": ["s"], "properties": {
        "s": {"type": "string", "pattern": "^[A-Z]+$", "minLength": 2, "maxLength": 4},
    }}
    op = _op(body)
    edges = {t.metadata["edge"] for t in boundaries.generate(op, _build(op), 422).tests}
    assert edges == {"below_min", "above_max"}


def test_g2_unique_items_has_no_duplicated_valid_edge():
    body = {"type": "object", "required": ["t"], "properties": {
        "t": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 3, "uniqueItems": True},
    }}
    op = _op(body)
    edges = {t.metadata["edge"] for t in boundaries.generate(op, _build(op), 422).tests}
    assert edges == {"below_min", "above_max"}


def _spec(tmp_path, document):
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return load_contract(path)


def test_parameter_and_media_type_examples_reach_the_schema(tmp_path):
    contract = _spec(tmp_path, {
        "openapi": "3.0.3", "info": {"title": "t", "version": "1"},
        "paths": {"/things/{id}": {"get": {
            "operationId": "getThing",
            "parameters": [
                {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}, "example": "abc"},
                {"name": "q", "in": "query", "required": True, "schema": {"type": "string"}, "example": "hello"},
            ],
            "responses": {"200": {"description": "ok", "content": {"application/json": {
                "schema": {"type": "object"}, "example": {"ok": True}}}}},
        }}},
    })
    op = contract.get("getThing")
    assert {p.name: p.schema["example"] for p in op.parameters} == {"id": "abc", "q": "hello"}
    assert op.responses["200"].schema["example"] == {"ok": True}
    result = doc_example_replay.generate(op)
    assert result.tests and result.tests[0].request["path"] == {"id": "abc"}
    assert result.tests[0].request["query"] == {"q": "hello"}


def test_g10_skips_when_a_required_query_param_has_no_example():
    op = _op(None, params=[Parameter("q", "query", True, {"type": "string"})])
    op = Operation(**{**op.__dict__, "method": "GET",
                      "responses": {"200": ResponseSpec("200", "application/json", {"example": {"a": 1}})}})
    result = doc_example_replay.generate(op)
    assert result.tests == [] and "no documented example" in result.skips[-1].reason


def test_bearer_scheme_name_is_case_insensitive(tmp_path):
    contract = _spec(tmp_path, {
        "openapi": "3.0.3", "info": {"title": "t", "version": "1"},
        "components": {"securitySchemes": {"b": {"type": "http", "scheme": "Bearer"}}},
        "security": [{"b": []}],
        "paths": {"/x": {"get": {"operationId": "x", "responses": {"200": {"description": "ok"}}}}},
    })
    assert contract.get("x").auth_headers == ("Authorization",)


def test_swagger2_x_example_nullable_and_response_examples():
    converted = convert_swagger2_to_openapi3({
        "swagger": "2.0", "info": {"title": "t", "version": "1"}, "produces": ["application/json"],
        "paths": {"/p": {"get": {
            "operationId": "p",
            "parameters": [{"name": "q", "in": "query", "type": "string", "x-nullable": True, "x-example": "hi"}],
            "responses": {"200": {"description": "ok", "schema": {"type": "object"},
                                  "examples": {"application/json": {"a": 1}}}},
        }}},
    })
    operation = converted["paths"]["/p"]["get"]
    assert operation["parameters"][0]["schema"] == {"type": "string", "nullable": True, "example": "hi"}
    assert operation["responses"]["200"]["content"]["application/json"]["example"] == {"a": 1}
