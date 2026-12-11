"""Real-world spec shapes: cookie parameters, recursive $refs, OpenAPI 3.1
keywords and header/cookie validity. Each case once crashed, wrongly blocked a
baseline or generated a request that violated the spec."""

import json

import pytest

from vqa.baseline import QAData, build_baseline
from vqa.baseline.validity import contradicts_contract, validate_positive_request
from vqa.config import ResourcesConfig
from vqa.contract import Operation, Parameter, ResponseSpec, load_contract
from vqa.rules import boundaries, invalid_value, required_missing
from vqa.rules.request_ops import baseline_to_request, get_at, remove_at, set_at


def _contract(tmp_path, paths, schemas=None, version="3.0.3"):
    spec = {"openapi": version, "info": {"title": "t", "version": "1"}, "paths": paths}
    if schemas:
        spec["components"] = {"schemas": schemas}
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return load_contract(path)


def _post(operation_id, parameters=(), body=None):
    operation = {"operationId": operation_id, "parameters": list(parameters),
                 "responses": {"200": {"description": "ok"}, "422": {"description": "bad"}}}
    if body is not None:
        operation["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
    return {"post": operation}


def _op(schema=None, parameters=(), content_type="application/json"):
    return Operation(
        operation_id="op", method="POST", path="/op", parameters=tuple(parameters),
        request_body_schema=schema, request_body_required=schema is not None,
        request_body_content_type=content_type if schema is not None else None,
        responses={"200": ResponseSpec("200"), "422": ResponseSpec("422")},
    )


def _baseline(op, qa=None):
    return build_baseline(op, qa or QAData(), ResourcesConfig())


# -- cookie parameters ---------------------------------------------------------


def _cookie_op():
    return _op(parameters=(
        Parameter("session", "cookie", True, {"type": "string"}),
        Parameter("theme", "cookie", False, {"type": "string", "enum": ["dark", "light"]}),
    ))


def test_required_cookie_is_built_and_optional_cookie_needs_qa_data():
    op = _cookie_op()
    assert [p.name for p in op.cookie_parameters] == ["session", "theme"]
    baseline = _baseline(op)
    assert not baseline.blocked
    assert baseline.cookies == {"session": "qa_session"}
    assert baseline.provenance["cookie.session"].location == "cookie"
    supplied = _baseline(op, QAData(common={"op": {"cookie.theme": "dark"}}))
    assert supplied.cookies == {"session": "qa_session", "theme": "dark"}


def test_cookie_value_follows_the_same_precedence_as_query_values():
    qa = QAData(common={"op": {"cookie.session": "common"}}, env={"op": {"cookie.session": "env"}})
    assert _baseline(_cookie_op(), qa).cookies["session"] == "env"


def test_request_carries_cookies_only_when_the_operation_has_them():
    assert "cookies" not in baseline_to_request(_baseline(_op()))
    request = baseline_to_request(_baseline(_cookie_op()))
    assert request["cookies"] == {"session": "qa_session"}
    assert validate_positive_request(_cookie_op(), request) == []


def test_request_ops_address_cookie_fields():
    request = {"path": {}, "query": {}, "headers": {}, "body": None}
    request = set_at(request, "cookie.session", "x")
    assert request["cookies"] == {"session": "x"}
    assert get_at(request, "cookie.session") == "x"
    assert remove_at(request, "cookie.session")["cookies"] == {}
    bare = {"path": {}, "query": {}, "headers": {}, "body": None}
    assert remove_at(bare, "cookie.session") == bare


def test_missing_required_cookie_fails_local_validation():
    errors = validate_positive_request(_cookie_op(), {"path": {}, "query": {}, "headers": {}, "body": None})
    assert errors == ["cookie.session: required input is missing"]


def test_required_cookie_gets_a_g3_test_and_text_only_invalid_value_tests():
    op = _cookie_op()
    baseline = _baseline(op)
    missing = required_missing.generate(op, baseline, 422)
    test = next(t for t in missing.tests if t.metadata["field"] == "cookie.session")
    assert test.request["cookies"] == {}
    invalid = invalid_value.generate(op, baseline, 422)
    variants = {t.metadata["variant"] for t in invalid.tests if t.metadata["field"] == "cookie.session"}
    assert variants == {"empty"}  # text on the wire: no wrong_type / null
    assert any(s.field == "cookie.session.wrong_type" for s in invalid.skips)


def test_cookie_parameters_load_from_a_spec(tmp_path):
    contract = _contract(tmp_path, {"/c": _post("c", [{"name": "sid", "in": "cookie", "required": True,
                                                       "schema": {"type": "string"}}])})
    assert [p.field_path for p in contract.get("c").cookie_parameters] == ["cookie.sid"]


# -- header validity -----------------------------------------------------------


def test_a_built_required_header_passes_local_validation():
    op = _op(parameters=(Parameter("X-Trace", "header", True, {"type": "string"}),))
    request = baseline_to_request(_baseline(op))
    assert request["headers"] == {"X-Trace": "qa_X-Trace"}
    assert validate_positive_request(op, request) == []


# -- dialect handling in the local validator -----------------------------------


def test_openapi_30_exclusive_bounds_are_not_read_as_the_number_one():
    schema = {"type": "integer", "minimum": -5, "exclusiveMinimum": True}
    op = _op(parameters=(Parameter("n", "query", True, schema),))

    def request(n):
        return {"path": {}, "query": {"n": n}, "headers": {}, "body": None}

    assert validate_positive_request(op, request(-3)) == []
    assert validate_positive_request(op, request(-5))


def test_nested_nullable_accepts_null_and_prefix_items_are_checked():
    nullable = _op({"type": "object", "properties": {"a": {"type": "string", "nullable": True}}})
    assert validate_positive_request(nullable, {"body": {"a": None}}) == []
    tuple_op = _op({"type": "array", "prefixItems": [{"type": "number"}, {"type": "string"}], "items": False})
    assert validate_positive_request(tuple_op, {"body": [5.0, "x"]}) == []
    assert validate_positive_request(tuple_op, {"body": ["x", 5.0]})


# -- recursion and large documents ----------------------------------------------


def test_self_referential_schemas_load_and_plan(tmp_path):
    schemas = {
        "Node": {"type": "object", "required": ["name", "child"], "properties": {
            "name": {"type": "string"},
            "child": {"$ref": "#/components/schemas/Node"},
            "kids": {"type": "array", "items": {"$ref": "#/components/schemas/Node"}}}},
        "Props": {"type": "object", "properties": {
            "properties": {"type": "object", "additionalProperties": {"$ref": "#/components/schemas/Props"}}}},
    }
    contract = _contract(tmp_path, {
        "/n": _post("createNode", body={"$ref": "#/components/schemas/Node"}),
        "/p": _post("createProps", body={"$ref": "#/components/schemas/Props"}),
    }, schemas)
    node = contract.get("createNode")
    assert node.request_body_schema["properties"]["name"] == {"type": "string"}
    assert node.request_body_schema["properties"]["child"] == {}  # the cycle is cut, not expanded forever
    for op in contract.operations:
        baseline = _baseline(op)
        assert not baseline.blocked
        required_missing.generate(op, baseline, 422)


def test_shared_component_schemas_stay_equal_between_operations(tmp_path):
    schemas = {"Item": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}}
    contract = _contract(tmp_path, {
        "/a": _post("a", body={"$ref": "#/components/schemas/Item"}),
        "/b": _post("b", body={"$ref": "#/components/schemas/Item"}),
    }, schemas)
    assert contract.get("a").request_body_schema == contract.get("b").request_body_schema
    assert contract.get("a").request_body_schema["required"] == ["name"]


# -- OpenAPI 3.1 / JSON Schema keywords ----------------------------------------


def test_boolean_schemas_and_prefix_items_build_valid_values():
    schema = {"type": "object", "required": ["pair", "any"], "properties": {
        "pair": {"type": "array", "prefixItems": [{"type": "number", "minimum": 5}, {"type": "string"}],
                 "items": False, "minItems": 2},
        "any": True}}
    op = _op(schema)
    baseline = _baseline(op)
    assert baseline.body["pair"] == [5.0, "qa_pair"]
    assert validate_positive_request(op, baseline_to_request(baseline)) == []


def test_all_of_keeps_the_tighter_bound_and_intersects_enums():
    schema = {"type": "object", "required": ["n", "e"], "properties": {
        "n": {"allOf": [{"type": "integer", "minimum": 5}, {"type": "integer", "minimum": 50}]},
        "e": {"allOf": [{"type": "string", "enum": ["a", "b"]}, {"enum": ["b", "c"]}]}}}
    assert _baseline(_op(schema)).body == {"n": 50, "e": "b"}


def test_enum_prefers_a_real_value_over_a_leading_null():
    op = _op(parameters=(Parameter("q", "query", True, {"type": ["string", "null"], "enum": [None, "a"]}),))
    assert _baseline(op).query == {"q": "a"}


def test_unique_enum_items_and_empty_arrays_are_generated_validly():
    schema = {"type": "object", "required": ["tags", "none"], "properties": {
        "tags": {"type": "array", "uniqueItems": True, "minItems": 2, "items": {"type": "string", "enum": ["a", "b"]}},
        "none": {"type": "array", "maxItems": 0, "items": {"type": "string"}}}}
    assert _baseline(_op(schema)).body == {"tags": ["a", "b"], "none": []}


def test_multiple_of_does_not_leak_float_noise():
    op = _op(parameters=(Parameter("x", "query", True, {"type": "number", "minimum": 1.25, "multipleOf": 0.1}),))
    assert _baseline(op).query == {"x": 1.3}


# -- boundaries -----------------------------------------------------------------


def test_boundaries_accept_a_type_list_and_drop_edges_the_schema_contradicts():
    schema = {"type": "object", "required": ["n", "m"], "properties": {
        "n": {"type": ["integer", "null"], "minimum": 1, "maximum": 5},
        "m": {"type": "integer", "minimum": 1, "maximum": 10, "multipleOf": 4}}}
    op = _op(schema)
    result = boundaries.generate(op, _baseline(op), 422)
    ids = {t.test_id for t in result.tests}
    assert "op.boundary.body.n.at_max" in ids
    assert "op.boundary.body.m.at_min" not in ids  # 1 is not a multiple of 4: not a valid positive
    assert "op.boundary.body.m.at_max" not in ids  # nor is 10
    assert any(s.field == "body.m" and "at_min" in s.reason for s in result.skips)


# -- expectations must follow from the spec -------------------------------------


def test_removing_a_field_another_one_of_branch_tolerates_is_not_a_g3_test():
    schema = {"oneOf": [
        {"type": "object", "required": ["a"], "properties": {"a": {"type": "string"}}},
        {"type": "object", "properties": {"b": {"type": "string"}}, "additionalProperties": False}]}
    op = _op(schema)
    baseline = _baseline(op)
    assert contradicts_contract(op, remove_at(baseline_to_request(baseline), "body.a"), expect_valid=False)
    result = required_missing.generate(op, baseline, 422)
    assert not [t for t in result.tests if t.metadata["field"] == "body.a"]
    assert any(s.rule == "G3" and s.field == "body.a" for s in result.skips)


def test_null_variant_is_skipped_when_the_enum_admits_null():
    schema = {"type": "object", "required": ["p"], "properties": {"p": {"type": "integer", "enum": [1, 2, None]}}}
    op = _op(schema)
    result = invalid_value.generate(op, _baseline(op), 422)
    assert not [t for t in result.tests if t.metadata["field"] == "body.p" and t.metadata["variant"] == "null"]


def test_form_encoded_bodies_get_no_wrong_type_for_string_fields():
    schema = {"type": "object", "required": ["name", "count"], "properties": {
        "name": {"type": "string"}, "count": {"type": "integer"}}}
    op = _op(schema, content_type="application/x-www-form-urlencoded")
    result = invalid_value.generate(op, _baseline(op), 422)
    variants = {(t.metadata["field"], t.metadata["variant"]) for t in result.tests}
    assert ("body.name", "wrong_type") not in variants  # 12345 is just "12345" on a form
    assert ("body.name", "null") not in variants
    assert ("body.count", "wrong_type") in variants


# -- dotted parameter names ------------------------------------------------------


@pytest.mark.parametrize("location,key", [("query", "query"), ("header", "headers"), ("cookie", "cookies")])
def test_request_ops_address_dotted_parameter_names(location, key):
    request = {"path": {}, "query": {}, "headers": {}, "body": None}
    request = set_at(request, f"{location}.page.size", 5)
    assert request[key] == {"page.size": 5}
    assert get_at(request, f"{location}.page.size") == 5
    assert remove_at(request, f"{location}.page.size")[key] == {}


def test_dotted_query_names_survive_planning(tmp_path):
    contract = _contract(tmp_path, {"/u": _post("u", [
        {"name": "page.size", "in": "query", "required": True,
         "schema": {"type": "integer", "minimum": 1, "maximum": 5}}])})
    op = contract.get("u")
    baseline = _baseline(op)
    assert required_missing.generate(op, baseline, 422).tests
    assert boundaries.generate(op, baseline, 422).tests
    assert invalid_value.generate(op, baseline, 422).tests
