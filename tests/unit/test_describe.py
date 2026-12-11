"""Covers `qa describe` -- direct QA-engineer feedback from an early pilot
that understanding a spec's real required fields/constraints/error codes
meant someone writing throwaway Python against the raw JSON ("depends on
an AI assistant"). This is the CLI-native replacement for that.
"""

from pathlib import Path

import pytest

from vqa.contract import load_contract
from vqa.describe import format_operation_detail, format_operation_list

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _contract():
    return load_contract(FIXTURE_SPEC)


def test_operation_list_includes_every_operation_with_method_and_path():
    text = format_operation_list(_contract())
    assert "6 operations" in text
    assert "createWidget" in text
    assert "POST" in text
    assert "/widgets" in text


def test_operation_detail_shows_required_and_optional_fields_distinctly():
    text = format_operation_detail(_contract(), "createWidget")
    # required fields marked with *
    assert "* app_id" in text
    assert "* label" in text
    assert "* quantity" in text
    assert "* metadata" in text
    # optional field (tags) present but NOT marked required
    assert "tags" in text
    assert "* tags" not in text


def test_operation_detail_shows_nested_required_object_fields():
    text = format_operation_detail(_contract(), "createWidget")
    assert "* note" in text  # metadata.note, nested required field


def test_operation_detail_shows_constraints():
    text = format_operation_detail(_contract(), "createWidget")
    assert "range 1..100" in text  # quantity minimum/maximum
    assert "length 3..20" in text  # label minLength/maxLength


def test_operation_detail_shows_enum_values():
    text = format_operation_detail(_contract(), "createWidget")
    assert "sticker" in text  # asset_type enum


def test_operation_detail_shows_spec_examples():
    text = format_operation_detail(_contract(), "createWidget")
    assert "app_123" in text  # app_id's spec example


def test_operation_detail_dedupes_identical_response_shapes():
    text = format_operation_detail(_contract(), "createWidget")
    # 201 has its own shape; only one OTHER status (422) shares ErrorEnvelope
    # -- shouldn't repeat the same schema body twice regardless, but the
    # real assertion here is that a shared group is only described ONCE.
    assert text.count("error_code") <= 1


def test_operation_detail_unknown_operation_raises_with_message():
    with pytest.raises(KeyError) as exc_info:
        format_operation_detail(_contract(), "nopeNotReal")
    assert "nopeNotReal" in str(exc_info.value)


def test_operation_detail_suggests_close_matches_for_typos():
    with pytest.raises(KeyError) as exc_info:
        format_operation_detail(_contract(), "createWidgetTypo")
    assert "createWidget" in str(exc_info.value)


def test_bodyless_response_shows_no_body_marker():
    text = format_operation_detail(_contract(), "deleteWidget")
    assert "(no body)" in text


def test_operation_with_no_parameters_says_so():
    text = format_operation_detail(_contract(), "createWidget")
    # createWidget has no path/query/header parameters in the fixture spec
    assert "Parameters: (none)" in text
