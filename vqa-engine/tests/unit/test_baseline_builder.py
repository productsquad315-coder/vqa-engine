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
