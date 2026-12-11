"""G6 -- invalid value: a field that's PRESENT but wrong (wrong type, an
enum value that doesn't exist, explicit null, or an empty string), never
tested by G3 (which only ever removes a field). Direct answer to pilot
feedback: "the engine only tests 'missing'; it never tests 'present but
invalid'."
"""

from pathlib import Path

from vqa.baseline import QAData, build_baseline
from vqa.config import ResourcesConfig
from vqa.contract import load_contract
from vqa.rules import invalid_value
from vqa.rules.request_ops import assert_single_fault, baseline_to_request, diff_field_paths

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"
VALIDATION_ERROR_STATUS = 422


def _baseline(op_id, qa_data=None, resources=None):
    contract = load_contract(FIXTURE_SPEC)
    op = contract.get(op_id)
    return op, build_baseline(op, qa_data or QAData(), resources or ResourcesConfig())


def _variants_for(tests, field):
    return {t.metadata["variant"] for t in tests if t.metadata.get("field") == field}


def test_wrong_type_generated_for_every_scalar_typed_field():
    op, baseline = _baseline("createWidget")
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "wrong_type" in _variants_for(result.tests, "body.app_id")
    assert "wrong_type" in _variants_for(result.tests, "body.quantity")
    quantity_test = next(
        t for t in result.tests if t.metadata.get("field") == "body.quantity" and t.metadata["variant"] == "wrong_type"
    )
    assert isinstance(quantity_test.request["body"]["quantity"], str)  # integer field, given a string
    assert quantity_test.expected_status == VALIDATION_ERROR_STATUS


def test_invalid_enum_only_generated_for_enum_fields():
    op, baseline = _baseline("createWidget")
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "invalid_enum" in _variants_for(result.tests, "body.asset_type")  # has enum
    assert "invalid_enum" not in _variants_for(result.tests, "body.app_id")  # no enum


def test_invalid_enum_value_is_provably_not_a_member():
    op, baseline = _baseline("createWidget")
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    test = next(
        t for t in result.tests if t.metadata.get("field") == "body.asset_type" and t.metadata["variant"] == "invalid_enum"
    )
    assert test.request["body"]["asset_type"] not in ("sticker", "badge", "coin")


def test_null_generated_for_a_non_nullable_field():
    op, baseline = _baseline("createWidget")
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "null" in _variants_for(result.tests, "body.app_id")
    test = next(t for t in result.tests if t.metadata.get("field") == "body.app_id" and t.metadata["variant"] == "null")
    assert test.request["body"]["app_id"] is None


def test_null_skipped_for_an_explicitly_nullable_field():
    from vqa.contract.model import Operation

    op = Operation(
        operation_id="opWithNullable",
        method="POST",
        path="/x",
        request_body_schema={
            "type": "object",
            "properties": {"q": {"type": "string", "nullable": True}},
            "required": ["q"],
        },
        request_body_required=True,
        responses={},
    )
    baseline = build_baseline(op, QAData(), ResourcesConfig())
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "null" not in _variants_for(result.tests, "body.q")
    null_skips = [s for s in result.skips if s.field == "body.q.null"]
    assert len(null_skips) == 1
    assert "allows null" in null_skips[0].reason


def test_empty_generated_only_for_string_fields_with_no_length_floor():
    op, baseline = _baseline("createWidget")
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    # app_id: string, no minLength -- empty IS generated, and since an empty
    # string is schema-VALID with no minLength floor (JSON Schema defaults
    # minLength to 0), it expects the HAPPY status, not rejection.
    assert "empty" in _variants_for(result.tests, "body.app_id")
    empty_test = next(
        t for t in result.tests if t.metadata.get("field") == "body.app_id" and t.metadata["variant"] == "empty"
    )
    assert empty_test.expected_status == 201
    assert empty_test.request["body"]["app_id"] == ""
    # label: string, minLength=3 -- empty is skipped (G2's below_min already
    # covers this territory), not silently dropped.
    assert "empty" not in _variants_for(result.tests, "body.label")
    label_skips = [s for s in result.skips if s.field == "body.label.empty"]
    assert len(label_skips) == 1
    assert "minLength" in label_skips[0].reason
    # quantity: integer, not a string at all -- no empty variant possible.
    assert "empty" not in _variants_for(result.tests, "body.quantity")


def test_omitted_not_generated_for_required_fields():
    # app_id is required -- omitting it is G3's job, not G6's; generating it
    # here too would be a near-duplicate test.
    op, baseline = _baseline("createWidget")
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "omitted" not in _variants_for(result.tests, "body.app_id")


def test_omitted_generated_for_an_optional_field_and_expects_the_happy_status():
    # tags is optional in the schema -- only appears in the baseline at all
    # because QA data explicitly supplies it (locked baseline rule).
    qa_data = QAData(common={"createWidget": {"body.tags": ["a"]}})
    op, baseline = _baseline("createWidget", qa_data=qa_data)
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "omitted" in _variants_for(result.tests, "body.tags")
    test = next(t for t in result.tests if t.metadata.get("field") == "body.tags" and t.metadata["variant"] == "omitted")
    assert test.expected_status == 201  # createWidget's single declared 2xx
    assert "tags" not in (test.request["body"] or {})


def test_every_generated_test_is_single_fault():
    op, baseline = _baseline("createWidget")
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    base_request = baseline_to_request(baseline)
    assert len(result.tests) > 0
    for t in result.tests:
        assert_single_fault(base_request, t.request, t.metadata["field"])
        affected = diff_field_paths(base_request, t.request)
        assert affected.issubset({t.metadata["field"]}) or all(
            p == t.metadata["field"] or p.startswith(t.metadata["field"] + ".") for p in affected
        )


def test_stable_id_format():
    op, baseline = _baseline("createWidget")
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    ids = {t.test_id for t in result.tests}
    assert "createWidget.invalid.body.app_id.wrong_type" in ids
    assert "createWidget.invalid.body.asset_type.invalid_enum" in ids


def test_skips_operation_with_blocked_baseline():
    op, baseline = _baseline("getWidget")
    assert baseline.blocked
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert result.tests == []


def test_never_targets_path_parameters():
    resources = ResourcesConfig.model_validate(
        {"fixtures": {"widget": ["createWidget"]}, "bind": {"path.widget_id": "widget"}}
    )
    op, baseline = _baseline("getWidget", resources=resources)
    assert not baseline.blocked
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    fields = {t.metadata["field"] for t in result.tests}
    assert not any(f.startswith("path.") for f in fields)


def test_empty_is_skipped_for_enum_fields_since_it_is_not_a_valid_member():
    # asset_type has an enum -- "" isn't one of its members, so expecting the
    # happy status would be wrong; invalid_enum already covers the field.
    op, baseline = _baseline("createWidget")
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "empty" not in _variants_for(result.tests, "body.asset_type")
    assert "invalid_enum" in _variants_for(result.tests, "body.asset_type")
    skips = [s for s in result.skips if s.field == "body.asset_type.empty"]
    assert len(skips) == 1 and "enum" in skips[0].reason


# -- optional fields the baseline never carries ------------------------------


def test_optional_body_field_is_tested_by_adding_it_to_the_baseline():
    op, baseline = _baseline("createWidget")
    assert "body.tags" not in baseline.field_paths()  # optional, not in the baseline
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    test = next(t for t in result.tests if t.test_id == "createWidget.invalid.body.tags.wrong_type")
    assert test.request["body"]["tags"] == "not_an_array"
    assert test.expected_status == VALIDATION_ERROR_STATUS
    assert test.metadata["optional"] is True


def test_optional_field_tests_remain_single_fault():
    op, baseline = _baseline("createWidget")
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    base_request = baseline_to_request(baseline)
    optional_tests = [t for t in result.tests if t.metadata.get("optional")]
    assert optional_tests
    for t in optional_tests:
        assert_single_fault(base_request, t.request, t.metadata["field"])


def _resources_bound_to_widget():
    return ResourcesConfig.model_validate(
        {"fixtures": {"widget": ["createWidget"]}, "bind": {"path.widget_id": "widget"}}
    )


def test_optional_query_wrong_type_needs_a_declared_rejection_status():
    op, baseline = _baseline("getWidget", resources=_resources_bound_to_widget())
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "wrong_type" not in _variants_for(result.tests, "query.verbose")
    assert any(
        skip.field == "query.verbose.wrong_type" and "not declare 422" in skip.reason
        for skip in result.skips
    )


def test_optional_query_wrong_type_is_generated_when_rejection_is_declared():
    from dataclasses import replace
    from vqa.contract.model import ResponseSpec

    op, baseline = _baseline("getWidget", resources=_resources_bound_to_widget())
    op = replace(op, responses={**op.responses, "422": ResponseSpec("422")})
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    test = next(t for t in result.tests if t.test_id == "getWidget.invalid.query.verbose.wrong_type")
    assert test.request["query"]["verbose"] == "not_a_boolean"
    assert test.metadata["optional"] is True


def test_null_is_never_generated_for_a_query_parameter():
    op, baseline = _baseline("getWidget", resources=_resources_bound_to_widget())
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "null" not in _variants_for(result.tests, "query.verbose")
    assert any(s.field == "query.verbose.null" and "query" in s.reason for s in result.skips)


def test_string_query_parameter_gets_no_wrong_type_test_since_everything_is_text_on_the_wire():
    from vqa.contract.model import Operation, Parameter, ResponseSpec

    op = Operation(
        operation_id="search",
        method="GET",
        path="/search",
        parameters=(Parameter(name="q", location="query", required=False, schema={"type": "string"}),),
        responses={"200": ResponseSpec("200")},
    )
    baseline = build_baseline(op, QAData(), ResourcesConfig())
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "wrong_type" not in _variants_for(result.tests, "query.q")
    assert any(s.field == "query.q.wrong_type" and "text on the wire" in s.reason for s in result.skips)


def test_query_array_uses_invalid_item_enum_not_a_fake_json_wrong_type():
    from vqa.contract.model import Operation, Parameter, ResponseSpec

    op = Operation(
        operation_id="findPets",
        method="GET",
        path="/pets",
        parameters=(Parameter(
            name="status", location="query", required=True,
            schema={"type": "array", "items": {"type": "string", "enum": ["available", "sold"]}},
        ),),
        responses={"200": ResponseSpec("200"), "422": ResponseSpec("422")},
    )
    baseline = build_baseline(op, QAData(), ResourcesConfig())
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert "wrong_type" not in _variants_for(result.tests, "query.status")
    invalid = next(test for test in result.tests if test.test_id == "findPets.invalid.query.status.invalid_enum")
    assert invalid.request["query"]["status"] == ["__not_a_valid_enum_value__"]
    assert invalid.metadata["expectation_trusted"] is True


def test_optional_header_parameters_are_never_overridden():
    from vqa.contract.model import Operation, Parameter, ResponseSpec

    op = Operation(
        operation_id="ping",
        method="GET",
        path="/ping",
        parameters=(Parameter(name="X-Api-Key", location="header", required=False, schema={"type": "string"}),),
        responses={"200": ResponseSpec("200")},
    )
    baseline = build_baseline(op, QAData(), ResourcesConfig())
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert not any(t.metadata.get("field", "").startswith("header.") for t in result.tests)


def test_optional_string_with_min_length_expects_rejection_for_empty():
    from vqa.contract.model import Operation, ResponseSpec

    op = Operation(
        operation_id="createThing",
        method="POST",
        path="/things",
        request_body_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "minLength": 3}},
            "required": [],
        },
        request_body_required=True,
        responses={"201": ResponseSpec("201")},
    )
    baseline = build_baseline(op, QAData(), ResourcesConfig())
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    test = next(t for t in result.tests if t.test_id == "createThing.invalid.body.name.empty")
    assert test.expected_status == VALIDATION_ERROR_STATUS  # "" is below minLength 3 -- invalid


def test_any_of_with_null_is_treated_as_nullable_and_typed_by_its_real_branch():
    from vqa.contract.model import Operation, ResponseSpec

    op = Operation(
        operation_id="createThing",
        method="POST",
        path="/things",
        request_body_schema={
            "type": "object",
            "properties": {"note": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
            "required": [],
        },
        request_body_required=True,
        responses={"201": ResponseSpec("201")},
    )
    baseline = build_baseline(op, QAData(), ResourcesConfig())
    result = invalid_value.generate(op, baseline, VALIDATION_ERROR_STATUS)
    variants = _variants_for(result.tests, "body.note")
    assert "null" not in variants  # explicitly allowed by the anyOf -- not invalid
    assert "wrong_type" in variants  # collapsed to string -> a number is the wrong type
