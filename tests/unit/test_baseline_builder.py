from pathlib import Path

from vqa.baseline import FieldSource, QAData, build_baseline
from vqa.config import ResourcesConfig
from vqa.contract import load_contract

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _contract():
    return load_contract(FIXTURE_SPEC)


def _resources(**kwargs) -> ResourcesConfig:
    return ResourcesConfig.model_validate(kwargs) if kwargs else ResourcesConfig()


# -- field inclusion ---------------------------------------------------------


def test_only_required_fields_are_included_by_default():
    op = _contract().get("createWidget")
    baseline = build_baseline(op, QAData(), _resources())
    assert set(baseline.body.keys()) == {"app_id", "label", "quantity", "asset_type", "metadata"}
    assert "tags" not in baseline.body  # optional, not supplied anywhere


def test_optional_field_appears_when_qa_data_supplies_it():
    qa_data = QAData(common={"createWidget": {"body.tags": ["x"]}})
    op = _contract().get("createWidget")
    baseline = build_baseline(op, qa_data, _resources())
    assert baseline.body["tags"] == ["x"]
    assert baseline.provenance["body.tags"].source == FieldSource.QA_DATA


def test_optional_query_param_appears_when_qa_data_supplies_it():
    qa_data = QAData(common={"getWidget": {"query.verbose": True, "path.widget_id": "w1"}})
    op = _contract().get("getWidget")
    baseline = build_baseline(op, qa_data, _resources())
    assert baseline.query == {"verbose": True}


# -- value-source priority ---------------------------------------------------


def test_env_data_wins_over_common_data():
    qa_data = QAData(
        common={"createWidget": {"body.app_id": "from_common"}},
        env={"createWidget": {"body.app_id": "from_env"}},
    )
    op = _contract().get("createWidget")
    baseline = build_baseline(op, qa_data, _resources())
    assert baseline.body["app_id"] == "from_env"
    assert baseline.provenance["body.app_id"].source == FieldSource.ENV_DATA


def test_common_data_wins_over_fixture_binding():
    # body.app_id is not normally fixture-bound, but if it were, common data
    # (a higher-priority source) must still win.
    qa_data = QAData(common={"createWidget": {"body.app_id": "from_common"}})
    resources = _resources(fixtures={"an_app": ["createWidget"]}, bind={"createWidget": {"body.app_id": "an_app"}})
    op = _contract().get("createWidget")
    baseline = build_baseline(op, qa_data, resources)
    assert baseline.body["app_id"] == "from_common"
    assert baseline.provenance["body.app_id"].source == FieldSource.QA_DATA


def test_fixture_binding_wins_over_spec_example():
    resources = _resources(fixtures={"widget": ["createWidget"]}, bind={"path.widget_id": "widget"})
    op = _contract().get("getWidget")
    baseline = build_baseline(op, QAData(), resources)
    assert baseline.path["widget_id"] == "<fixture:widget>"
    assert baseline.provenance["path.widget_id"].source == FieldSource.FIXTURE


def test_spec_example_wins_over_default_and_constant():
    op = _contract().get("createWidget")
    baseline = build_baseline(op, QAData(), _resources())
    assert baseline.body["app_id"] == "app_123"  # spec example
    assert baseline.provenance["body.app_id"].source == FieldSource.SPEC_EXAMPLE


def test_enum_first_value_wins_over_constant():
    op = _contract().get("createWidget")
    baseline = build_baseline(op, QAData(), _resources())
    assert baseline.body["asset_type"] == "sticker"  # first enum value
    assert baseline.provenance["body.asset_type"].source == FieldSource.SPEC_DEFAULT


def test_constant_fallback_by_type_and_format():
    op = _contract().get("createWidget")
    baseline = build_baseline(op, QAData(), _resources())
    assert baseline.body["label"] == "qa_label"  # plain string, no example/default/enum
    assert baseline.provenance["body.label"].source == FieldSource.CONSTANT
    assert baseline.body["quantity"] == 1  # integer constant


def test_nested_required_object_field_is_recursively_resolved():
    op = _contract().get("createWidget")
    baseline = build_baseline(op, QAData(), _resources())
    assert baseline.body["metadata"] == {"note": "qa_note"}
    assert baseline.provenance["body.metadata.note"].source == FieldSource.CONSTANT


# -- blocking -----------------------------------------------------------------


def test_missing_fixture_binding_produces_correctly_worded_blocked_baseline():
    op = _contract().get("getWidget")
    baseline = build_baseline(op, QAData(), _resources())
    assert baseline.blocked is True
    assert baseline.blocked_reason == (
        "path.widget_id needs a bound fixture -- none configured in resources.yaml"
    )


def test_qa_data_for_a_path_param_avoids_the_block():
    qa_data = QAData(common={"getWidget": {"path.widget_id": "w_explicit"}})
    op = _contract().get("getWidget")
    baseline = build_baseline(op, qa_data, _resources())
    assert baseline.blocked is False
    assert baseline.path["widget_id"] == "w_explicit"


def test_operation_without_path_params_never_blocks():
    op = _contract().get("createWidget")
    baseline = build_baseline(op, QAData(), _resources())
    assert baseline.blocked is False


# -- array item values never leak the internal "[]" path marker --------------


def test_generated_array_item_values_do_not_contain_the_internal_path_marker(tmp_path):
    import json

    spec = {
        "openapi": "3.0.3",
        "info": {"title": "arrays", "version": "1"},
        "paths": {"/things": {"post": {
            "operationId": "findThings",
            "parameters": [{
                "name": "tags", "in": "query", "required": True,
                "schema": {"type": "array", "items": {"type": "string"}},
            }],
            "requestBody": {"required": True, "content": {"application/json": {"schema": {
                "type": "object", "required": ["labels", "grid"],
                "properties": {
                    "labels": {"type": "array", "items": {"type": "string"}},
                    "grid": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                },
            }}}},
            "responses": {"200": {"description": "ok"}},
        }}},
    }
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")

    baseline = build_baseline(load_contract(spec_path).get("findThings"), QAData(), _resources())

    assert baseline.query == {"tags": ["qa_tags"]}
    assert baseline.body == {"labels": ["qa_labels"], "grid": [["qa_grid"]]}


# -- QA data beneath a container-level example/default (regression) ---------
#
# Found hardening Govi Testing Engine against restful-booker: its `Booking` request schema
# has an object-level `example` (normal for a hand-authored spec supporting
# G10 doc-example replay) with no documented example on the object's own
# children. Before this fix, resolve() returned a schema's own object-level
# `example`/`default` wholesale and never recursed into its children -- the
# ONLY place a child's own QA data is ever looked up. That silently
# defeated QA data nested under such an object (priority 1 losing to
# priority 4/5, backwards from this module's own documented order, and a
# silent contradiction of "Field inclusion ... at any nesting depth"),
# cutting required-missing/invalid-value coverage for every field under
# the object down to nothing without any error or skip record.


def _write_spec(tmp_path, spec: dict) -> Path:
    import json

    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    return spec_path


def _object_example_spec() -> dict:
    return {
        "openapi": "3.0.3",
        "info": {"title": "container-example", "version": "1"},
        "paths": {"/bookings": {"post": {
            "operationId": "createBooking",
            "requestBody": {"required": True, "content": {"application/json": {"schema": {
                "type": "object",
                "required": ["firstname", "lastname"],
                "properties": {
                    "firstname": {"type": "string"},
                    "lastname": {"type": "string"},
                },
                "example": {"firstname": "Jim", "lastname": "Brown"},
            }}}},
            "responses": {"200": {"description": "ok"}},
        }}},
    }


def test_qa_data_beneath_an_object_level_example_still_wins(tmp_path):
    spec_path = _write_spec(tmp_path, _object_example_spec())
    qa_data = QAData(common={"createBooking": {"body.firstname": "Alice"}})
    op = load_contract(spec_path).get("createBooking")

    baseline = build_baseline(op, qa_data, _resources())

    assert baseline.body["firstname"] == "Alice"
    assert baseline.provenance["body.firstname"].source == FieldSource.QA_DATA
    # lastname has no override of its own -- once the object decomposes, a
    # sibling with no override of its own and no example at ITS level falls
    # to the ordinary per-field default (constant), same as any other object
    # with no example at all (see test_nested_required_object_field_is_recursively_resolved).
    assert baseline.provenance["body.lastname"].source == FieldSource.CONSTANT


def test_object_level_example_still_wins_wholesale_with_no_qa_data_beneath(tmp_path):
    # No QA data at all for this operation: the pre-existing, unaffected
    # behavior -- an object-level example is still taken atomically.
    spec_path = _write_spec(tmp_path, _object_example_spec())
    op = load_contract(spec_path).get("createBooking")

    baseline = build_baseline(op, QAData(), _resources())

    assert baseline.body == {"firstname": "Jim", "lastname": "Brown"}
    assert baseline.provenance["body"].source == FieldSource.SPEC_EXAMPLE


# -- an OPTIONAL container with QA data only on a descendant (regression) ---
#
# Found hardening Govi Testing Engine against the OpenAPI 3.2 "Train Travel API" spec: its
# BookingPayment.source field is an OPTIONAL `oneOf` of two polymorphic
# payment-source objects (card / bank account) -- common for a real spec,
# where "please include this optional field and let the engine fill in the
# rest" is naturally spelled as QA data targeting one of the field's own
# properties (e.g. `body.source.number`), never the container itself.
# Before this fix, the object-properties loop only included an optional
# property when ITS OWN exact path was a key in QA data -- a
# descendant-only override didn't count, so `source` (and every override
# beneath it) was silently dropped with no value, no skip, no error. This
# directly contradicted builder.py's own "any optional field explicitly
# supplied in QA data, at any nesting depth" field-inclusion promise.


def _source_oneof_spec() -> dict:
    return {
        "openapi": "3.0.3",
        "info": {"title": "oneof-source", "version": "1"},
        "paths": {"/payments": {"post": {
            "operationId": "createPayment",
            "requestBody": {"required": True, "content": {"application/json": {"schema": {
                "type": "object",
                "properties": {
                    "amount": {"type": "number"},
                    "source": {
                        "oneOf": [
                            {"type": "object", "required": ["name", "number"], "properties": {
                                "name": {"type": "string"},
                                "number": {"type": "string"},
                            }},
                        ],
                    },
                },
            }}}},
            "responses": {"200": {"description": "ok"}},
        }}},
    }


def test_optional_field_with_only_a_descendant_qa_override_is_still_included(tmp_path):
    spec_path = _write_spec(tmp_path, _source_oneof_spec())
    qa_data = QAData(common={"createPayment": {"body.source.name": "Jane Doe"}})
    op = load_contract(spec_path).get("createPayment")

    baseline = build_baseline(op, qa_data, _resources())

    assert baseline.body == {"source": {"name": "Jane Doe", "number": "qa_number"}}
    assert baseline.provenance["body.source.name"].source == FieldSource.QA_DATA
    assert baseline.provenance["body.source"].source == FieldSource.CONSTANT
    assert "amount" not in baseline.body  # still excluded: no override of its own, nor beneath it


def test_optional_field_with_no_qa_override_at_all_is_still_excluded(tmp_path):
    # Unaffected control: with no QA data at all, "source" (optional, no
    # example/default) is excluded exactly as before this fix.
    spec_path = _write_spec(tmp_path, _source_oneof_spec())
    op = load_contract(spec_path).get("createPayment")

    baseline = build_baseline(op, QAData(), _resources())

    assert baseline.body == {}


def test_optional_parameter_with_only_a_descendant_qa_override_is_still_included(tmp_path):
    # The same inclusion bug, in build_parameters() rather than the object
    # branch of _constant(): an optional deepObject query parameter whose
    # schema is itself an object.
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "nested-param", "version": "1"},
        "paths": {"/things": {"get": {
            "operationId": "findThings",
            "parameters": [{
                "name": "filter", "in": "query", "required": False,
                "style": "deepObject", "explode": True,
                "schema": {"type": "object", "properties": {
                    "name": {"type": "string"},
                    "status": {"type": "string"},
                }},
            }],
            "responses": {"200": {"description": "ok"}},
        }}},
    }
    spec_path = _write_spec(tmp_path, spec)
    qa_data = QAData(common={"findThings": {"query.filter.name": "widget"}})
    op = load_contract(spec_path).get("findThings")

    baseline = build_baseline(op, qa_data, _resources())

    # "status" has no override of its own, nor beneath it -- it stays
    # excluded, consistent with "only required fields, plus any optional
    # field explicitly supplied in QA data" applied at this nesting depth too.
    assert baseline.query["filter"] == {"name": "widget"}
