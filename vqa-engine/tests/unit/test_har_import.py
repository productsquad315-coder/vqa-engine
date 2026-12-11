"""qa import-har's core logic: no AI, no network -- deterministic parsing,
path-template matching, and secret redaction. See docs/KEPLOY_INTEGRATION.md."""

import json
from pathlib import Path

import pytest

from vqa.contract import load_contract
from vqa.har_import import (
    HarImportError,
    _parse_body,
    _redact_headers,
    _strip_sensitive_fields,
    import_entries,
    load_har_entries,
    match_operation,
)

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _contract():
    return load_contract(FIXTURE_SPEC)


def test_match_operation_extracts_path_params():
    op, params = match_operation("GET", "/widgets/abc123", _contract().operations)
    assert op.operation_id == "getWidget"
    assert params == {"widget_id": "abc123"}


def test_match_operation_prefers_the_more_specific_template():
    op, _ = match_operation("GET", "/widgets/abc123/events", _contract().operations)
    assert op.operation_id == "getWidgetAudit"


def test_match_operation_returns_none_for_an_unknown_path():
    assert match_operation("GET", "/nope", _contract().operations) is None


def test_match_operation_is_method_sensitive():
    assert match_operation("DELETE", "/widgets", _contract().operations) is None  # DELETE needs a widget_id
    op, _ = match_operation("DELETE", "/widgets/abc123", _contract().operations)
    assert op.operation_id == "deleteWidget"


def test_redact_headers_strips_known_sensitive_names_case_insensitively():
    headers = [
        {"name": "authorization", "value": "Bearer secret"},
        {"name": "Accept", "value": "application/json"},
        {"name": "Cookie", "value": "session=xyz"},
    ]
    kept, redacted = _redact_headers(headers, extra_sensitive=set())
    assert kept == {"Accept": "application/json"}
    assert set(redacted) == {"authorization", "Cookie"}


def test_redact_headers_honors_project_specific_sensitive_fields():
    headers = [{"name": "X-Custom-Secret", "value": "s"}, {"name": "X-Plain", "value": "p"}]
    kept, redacted = _redact_headers(headers, extra_sensitive={"x-custom-secret"})
    assert kept == {"X-Plain": "p"}
    assert redacted == ["X-Custom-Secret"]


def test_redact_headers_skips_http2_pseudo_headers():
    headers = [{"name": ":authority", "value": "api.example.com"}, {"name": "Accept", "value": "*/*"}]
    kept, redacted = _redact_headers(headers, extra_sensitive=set())
    assert kept == {"Accept": "*/*"}
    assert redacted == []


def test_parse_body_accepts_a_json_object():
    body, err = _parse_body({"mimeType": "application/json", "text": '{"a": 1}'})
    assert err is None and body == {"a": 1}


def test_parse_body_rejects_a_json_array():
    body, err = _parse_body({"mimeType": "application/json", "text": "[1, 2]"})
    assert body is None and "object" in err


def test_parse_body_rejects_non_json_content_type():
    body, err = _parse_body({"mimeType": "application/x-www-form-urlencoded", "text": "a=1"})
    assert body is None and "JSON" in err


def test_parse_body_handles_missing_body():
    assert _parse_body(None) == ({}, None)


def test_load_har_entries_rejects_a_non_har_file(tmp_path):
    p = tmp_path / "x.har"
    p.write_text(json.dumps({"not": "a har"}), encoding="utf-8")
    with pytest.raises(HarImportError):
        load_har_entries(p)


def test_load_har_entries_rejects_invalid_json(tmp_path):
    p = tmp_path / "x.har"
    p.write_text("not json", encoding="utf-8")
    with pytest.raises(HarImportError):
        load_har_entries(p)


# -- _strip_sensitive_fields -----------------------------------------------------


def test_strip_sensitive_fields_drops_a_top_level_key():
    value, removed = _strip_sensitive_fields({"api_key": "live-secret", "widget_id": "w1"}, {"api_key"}, "query")
    assert value == {"widget_id": "w1"}
    assert removed == ["query.api_key"]


def test_strip_sensitive_fields_drops_a_nested_key():
    value, removed = _strip_sensitive_fields({"user": {"password": "p", "name": "n"}}, {"password"}, "body")
    assert value == {"user": {"name": "n"}}
    assert removed == ["body.user.password"]


def test_strip_sensitive_fields_drops_inside_a_list():
    value, removed = _strip_sensitive_fields({"users": [{"password": "p", "name": "a"}]}, {"password"}, "body")
    assert value == {"users": [{"name": "a"}]}
    assert removed == ["body.users[0].password"]


def test_strip_sensitive_fields_is_case_insensitive():
    value, removed = _strip_sensitive_fields({"API_KEY": "s"}, {"api_key"}, "query")
    assert value == {}
    assert removed == ["query.API_KEY"]


def test_strip_sensitive_fields_leaves_non_matching_keys_untouched():
    value, removed = _strip_sensitive_fields({"widget_id": "w1"}, {"api_key"}, "query")
    assert value == {"widget_id": "w1"}
    assert removed == []


# -- import_entries end to end --------------------------------------------------


def _entry(method, url, status, headers=None, post_data=None):
    return {
        "request": {"method": method, "url": url, "headers": headers or [], **({"postData": post_data} if post_data else {})},
        "response": {"status": status},
    }


def test_import_entries_produces_a_valid_casedef_shaped_dict():
    from vqa.config.models import CaseDef

    entries = [_entry("GET", "https://api.example.com/widgets/abc123", 200)]
    results = import_entries(entries, _contract(), [])
    assert len(results) == 1 and results[0].status == "imported"
    CaseDef(**results[0].case)  # must validate like any hand-written case


def test_import_entries_skips_unmatched_paths_with_a_reason():
    entries = [_entry("GET", "https://api.example.com/nope", 404)]
    [result] = import_entries(entries, _contract(), [])
    assert result.status == "skipped_no_match"
    assert "no operation" in result.detail


def test_import_entries_never_persists_a_redacted_header_value():
    entries = [_entry("GET", "https://api.example.com/widgets/abc123", 200, headers=[{"name": "Authorization", "value": "Bearer live-secret"}])]
    [result] = import_entries(entries, _contract(), [])
    assert result.status == "imported"
    assert "live-secret" not in json.dumps(result.case)
    assert "Authorization" in result.redacted_headers


def test_import_entries_captures_query_params():
    entries = [_entry("GET", "https://api.example.com/widgets/abc123?verbose=true", 200)]
    [result] = import_entries(entries, _contract(), [])
    assert result.case["query"] == {"verbose": "true"}


def test_import_entries_imports_a_json_object_body():
    body = {"app_id": "a", "label": "l", "quantity": 1, "asset_type": "sticker", "metadata": {"note": "n"}}
    entries = [_entry("POST", "https://api.example.com/widgets", 201, post_data={"mimeType": "application/json", "text": json.dumps(body)})]
    [result] = import_entries(entries, _contract(), [])
    assert result.status == "imported"
    assert result.case["body"] == body
    assert result.case["expect"]["status"] == 201


def test_import_entries_skips_a_non_json_array_body_with_a_reason():
    entries = [_entry("POST", "https://api.example.com/widgets", 201, post_data={"mimeType": "application/json", "text": "[1,2]"})]
    [result] = import_entries(entries, _contract(), [])
    assert result.status == "skipped_unsupported_body"
    assert result.operation_id == "createWidget"


def test_import_entries_reports_a_malformed_entry_without_crashing():
    entries = [{"not": "a valid entry"}]
    [result] = import_entries(entries, _contract(), [])
    assert result.status == "skipped_malformed"


def test_import_entries_never_persists_a_secret_query_param_value():
    entries = [_entry("GET", "https://api.example.com/widgets/abc123?api_key=live-secret&verbose=true", 200)]
    [result] = import_entries(entries, _contract(), [])
    assert result.status == "imported"
    assert "live-secret" not in json.dumps(result.case)
    assert result.case["query"] == {"verbose": "true"}
    assert "query.api_key" in result.redacted_fields


def test_import_entries_never_persists_a_secret_body_field_value():
    body = {"app_id": "a", "password": "live-secret", "metadata": {"token": "also-secret"}}
    entries = [_entry("POST", "https://api.example.com/widgets", 201, post_data={"mimeType": "application/json", "text": json.dumps(body)})]
    [result] = import_entries(entries, _contract(), [])
    assert result.status == "imported"
    assert "live-secret" not in json.dumps(result.case)
    assert "also-secret" not in json.dumps(result.case)
    assert result.case["body"] == {"app_id": "a", "metadata": {}}
    assert set(result.redacted_fields) == {"body.password", "body.metadata.token"}


def test_import_entries_honors_project_specific_sensitive_fields_in_query_and_body():
    entries = [_entry(
        "POST", "https://api.example.com/widgets?x_custom_secret=s",
        201, post_data={"mimeType": "application/json", "text": json.dumps({"x_custom_secret": "s2"})},
    )]
    [result] = import_entries(entries, _contract(), ["x_custom_secret"])
    assert result.status == "imported"
    assert "s2" not in json.dumps(result.case)
    assert result.case["query"] == {}
    assert result.case["body"] == {}
    assert set(result.redacted_fields) == {"query.x_custom_secret", "body.x_custom_secret"}


def test_imported_case_never_sets_an_expect_body_leaving_schema_check_to_g4():
    entries = [_entry("GET", "https://api.example.com/widgets/abc123", 200)]
    [result] = import_entries(entries, _contract(), [])
    assert "body" not in result.case["expect"]
