from pathlib import Path

import pytest

from vqa.baseline import build_baseline, QAData
from vqa.config import ResourcesConfig
from vqa.contract import load_contract
from vqa.rules import boundaries, happy_path, required_missing
from vqa.rules.request_ops import assert_single_fault, baseline_to_request, diff_field_paths

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"
VALIDATION_ERROR_STATUS = 422


def _baseline(op_id, qa_data=None, resources=None):
    contract = load_contract(FIXTURE_SPEC)
    op = contract.get(op_id)
    return op, build_baseline(op, qa_data or QAData(), resources or ResourcesConfig())


# -- G1 happy path -------------------------------------------------------


def test_g1_generates_exactly_one_test_with_the_declared_2xx():
    op, baseline = _baseline("createWidget")
    result = happy_path.generate(op, baseline)
    assert len(result.tests) == 1
    assert result.tests[0].test_id == "createWidget.happy"
    assert result.tests[0].expected_status == 201
    assert result.skips == []


def test_g1_skips_operation_with_multiple_2xx(monkeypatch):
    from vqa.contract.model import Operation, ResponseSpec

    op = Operation(
        operation_id="weird",
        method="GET",
        path="/weird",
        responses={
            "200": ResponseSpec("200"),
            "201": ResponseSpec("201"),
        },
    )
    from vqa.baseline import Baseline

    baseline = Baseline(operation_id="weird")
    result = happy_path.generate(op, baseline)
    assert result.tests == []
    assert len(result.skips) == 1
    assert "multiple 2xx" in result.skips[0].reason


def test_g1_carries_blocked_flag_through():
    op, baseline = _baseline("getWidget")  # blocked: no fixture bound
    assert baseline.blocked
    result = happy_path.generate(op, baseline)
    assert len(result.tests) == 1
    assert result.tests[0].blocked is True
    assert "needs a bound fixture" in result.tests[0].blocked_reason


# -- G2 boundaries ---------------------------------------------------------


def test_g2_generates_four_edges_per_constrained_field():
    op, baseline = _baseline("createWidget")
    result = boundaries.generate(op, baseline, VALIDATION_ERROR_STATUS)
    edges_for_quantity = {
        t.metadata["edge"] for t in result.tests if t.metadata.get("field") == "body.quantity"
    }
    assert edges_for_quantity == {"below_min", "at_min", "at_max", "above_max"}


def test_g2_in_range_edges_expect_happy_status_out_of_range_expect_validation_status():
    op, baseline = _baseline("createWidget")
    result = boundaries.generate(op, baseline, VALIDATION_ERROR_STATUS)
    by_edge = {
        t.metadata["edge"]: t.expected_status
        for t in result.tests
        if t.metadata.get("field") == "body.quantity"
    }
    assert by_edge["at_min"] == 201
    assert by_edge["at_max"] == 201
    assert by_edge["below_min"] == VALIDATION_ERROR_STATUS
    assert by_edge["above_max"] == VALIDATION_ERROR_STATUS


def test_g2_every_generated_test_is_single_fault():
    op, baseline = _baseline("createWidget")
    result = boundaries.generate(op, baseline, VALIDATION_ERROR_STATUS)
    base_request = baseline_to_request(baseline)
    assert len(result.tests) > 0
    for t in result.tests:
        # Must not raise -- explicit, not just documented.
        assert_single_fault(base_request, t.request, t.metadata["field"])
        # Usually the edge value differs from baseline, but an edge can
        # legitimately coincide with it (e.g. minimum == the baseline
        # constant); the real guarantee is "no *other* field changed".
        affected = diff_field_paths(base_request, t.request)
        assert affected.issubset({t.metadata["field"]})


def test_g2_skips_unconstrained_anyof_branch():
    from vqa.contract.model import Operation, Parameter

    op = Operation(
        operation_id="opWithAnyOf",
        method="GET",
        path="/x",
        parameters=(
            Parameter(
                name="q",
                location="query",
                required=True,
                schema={"anyOf": [{"format": "uri"}, {"type": "string"}]},
            ),
        ),
        responses={},
    )
    from vqa.baseline import build_baseline

    baseline = build_baseline(op, QAData(), ResourcesConfig())
    result = boundaries.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert result.tests == []
    assert len(result.skips) == 1
    assert "anyOf" in result.skips[0].reason


def test_g2_does_not_touch_unconstrained_fields():
    op, baseline = _baseline("createWidget")
    result = boundaries.generate(op, baseline, VALIDATION_ERROR_STATUS)
    fields = {t.metadata["field"] for t in result.tests}
    assert "body.app_id" not in fields  # no min/max/length/items constraint


def test_g2_skips_operation_with_blocked_baseline():
    op, baseline = _baseline("getWidget")
    assert baseline.blocked
    result = boundaries.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert result.tests == []


# -- G3 missing required ---------------------------------------------------


def test_g3_one_test_per_required_field_body_only():
    op, baseline = _baseline("createWidget")
    result = required_missing.generate(op, baseline, VALIDATION_ERROR_STATUS)
    fields = {t.metadata["field"] for t in result.tests}
    assert fields == {
        "body",
        "body.app_id",
        "body.label",
        "body.quantity",
        "body.asset_type",
        "body.metadata",
        "body.metadata.note",
    }
    assert all(t.expected_status == VALIDATION_ERROR_STATUS for t in result.tests)


def test_g3_never_targets_path_parameters():
    resources = ResourcesConfig.model_validate(
        {"fixtures": {"widget": ["createWidget"]}, "bind": {"path.widget_id": "widget"}}
    )
    op, baseline = _baseline("getWidget", resources=resources)
    assert not baseline.blocked
    result = required_missing.generate(op, baseline, VALIDATION_ERROR_STATUS)
    fields = {t.metadata["field"] for t in result.tests}
    assert not any(f.startswith("path.") for f in fields)


def test_g3_every_generated_test_is_single_fault():
    op, baseline = _baseline("createWidget")
    result = required_missing.generate(op, baseline, VALIDATION_ERROR_STATUS)
    base_request = baseline_to_request(baseline)
    assert len(result.tests) > 0
    for t in result.tests:
        assert_single_fault(base_request, t.request, t.metadata["field"])


def test_g3_skips_operation_with_blocked_baseline():
    op, baseline = _baseline("getWidget")
    assert baseline.blocked
    result = required_missing.generate(op, baseline, VALIDATION_ERROR_STATUS)
    assert result.tests == []


def test_g3_stable_id_format():
    op, baseline = _baseline("createWidget")
    result = required_missing.generate(op, baseline, VALIDATION_ERROR_STATUS)
    ids = {t.test_id for t in result.tests}
    assert "createWidget.required.body.app_id" in ids
    assert "createWidget.required.body.metadata.note" in ids


# -- field paths can address array elements ----------------------------------


def test_set_get_and_remove_address_an_array_element_by_index():
    from vqa.rules.request_ops import get_at, remove_at, set_at

    request = {"path": {}, "query": {}, "headers": {}, "body": {"items": [{"id": "a"}, {"id": "b"}], "grid": [[1, 2]]}}

    assert get_at(request, "body.items[1].id") == "b"
    assert set_at(request, "body.items[0].id", "x")["body"]["items"][0] == {"id": "x"}
    assert set_at(request, "body.grid[0][1]", 9)["body"]["grid"] == [[1, 9]]
    assert remove_at(request, "body.items[0]")["body"]["items"] == [{"id": "b"}]
    assert request["body"]["items"][0] == {"id": "a"}  # the original is untouched


def test_a_literal_bracketed_parameter_name_still_addresses_itself():
    from vqa.rules.request_ops import get_at, set_at

    request = {"path": {}, "query": {"filter[0]": "x"}, "headers": {}, "body": None}

    assert get_at(request, "query.filter[0]") == "x"
    assert set_at(request, "query.filter[0]", "y")["query"] == {"filter[0]": "y"}


def test_a_fixture_placeholder_inside_a_body_array_is_found_and_resolved_in_place():
    from vqa.execution.fixtures import _find_placeholders
    from vqa.rules.request_ops import set_at

    request = {"path": {}, "query": {}, "headers": {}, "body": {"owners": ["<fixture:owner>", "fixed"]}}

    [(field_path, fixture_name)] = _find_placeholders(request).items()
    resolved = set_at(request, field_path, "owner-123")

    assert fixture_name == "owner"
    assert resolved["body"] == {"owners": ["owner-123", "fixed"]}
