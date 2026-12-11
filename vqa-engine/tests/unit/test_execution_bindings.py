from datetime import datetime, timezone

import pytest

from vqa.execution.bindings import (
    BindingError,
    extract_json_path,
    generate_run_id,
    resolve_value,
)


def test_run_id_is_deterministic_given_same_inputs():
    when = datetime(2026, 9, 21, 14, 32, 5, tzinfo=timezone.utc)
    a = generate_run_id("qa", when)
    b = generate_run_id("qa", when)
    assert a == b
    assert "qa" in a


def test_run_id_differs_by_environment_or_time():
    when = datetime(2026, 9, 21, 14, 32, 5, tzinfo=timezone.utc)
    assert generate_run_id("qa", when) != generate_run_id("local", when)
    later = datetime(2026, 9, 21, 14, 33, 5, tzinfo=timezone.utc)
    assert generate_run_id("qa", when) != generate_run_id("qa", later)


def test_extract_json_path_simple_and_nested():
    data = {"code_id": "c1", "nested": {"a": {"b": [10, 20, 30]}}}
    assert extract_json_path(data, "$.code_id") == "c1"
    assert extract_json_path(data, "$.nested.a.b[1]") == 20


def test_extract_json_path_missing_key_raises_binding_error():
    with pytest.raises(BindingError):
        extract_json_path({"a": 1}, "$.b")


def test_resolve_value_whole_token_preserves_type():
    resolved = resolve_value({"path": {"code_id": "${id}"}}, {"id": 42})
    assert resolved["path"]["code_id"] == 42  # not "42"


def test_resolve_value_embedded_token_interpolates_as_string():
    resolved = resolve_value("prefix-${id}-suffix", {"id": 7})
    assert resolved == "prefix-7-suffix"


def test_resolve_value_run_id_token():
    resolved = resolve_value({"note": "run=${run_id}"}, {"run_id": "qa-20260921"})
    assert resolved["note"] == "run=qa-20260921"


def test_resolve_value_unknown_token_raises():
    with pytest.raises(BindingError):
        resolve_value("${nope}", {})


def test_resolve_value_recurses_through_lists():
    resolved = resolve_value(["${a}", {"x": "${a}"}], {"a": "val"})
    assert resolved == ["val", {"x": "val"}]
