import pytest

from vqa.config.secrets import resolve_secrets


def test_env_token_resolves_from_environment(monkeypatch):
    monkeypatch.setenv("MY_VAR", "hello")
    result = resolve_secrets({"a": "${env:MY_VAR}"}, "qa.yaml")
    assert result.resolved == {"a": "hello"}
    assert result.errors == []
    assert result.secret_field_paths == set()  # env: is not marked secret


def test_secret_token_resolves_and_is_marked_secret(monkeypatch):
    monkeypatch.setenv("API_KEY", "topsecret")
    result = resolve_secrets({"headers": {"X-Key": "${secret:API_KEY}"}}, "qa.yaml")
    assert result.resolved == {"headers": {"X-Key": "topsecret"}}
    assert result.errors == []
    assert "headers.X-Key" in result.secret_field_paths


def test_missing_env_var_is_a_config_error_not_an_exception(monkeypatch):
    monkeypatch.delenv("MISSING_ONE", raising=False)
    result = resolve_secrets({"a": "${secret:MISSING_ONE}"}, "qa.yaml")
    assert len(result.errors) == 1
    error = result.errors[0]
    assert error.file == "qa.yaml"
    assert error.field == "a"
    # the error must never contain a resolved secret value (there is none here,
    # but it also must not leak anything else sensitive-looking)
    assert "MISSING_ONE" in error.message


def test_missing_token_can_remain_unresolved_for_non_execution_work(monkeypatch):
    monkeypatch.delenv("MISSING_ONE", raising=False)
    result = resolve_secrets({"a": "${secret:MISSING_ONE}"}, "qa.yaml", allow_unresolved=True)
    assert result.resolved == {"a": "${secret:MISSING_ONE}"}
    assert result.errors == []
    assert result.secret_field_paths == {"a"}


def test_plain_strings_pass_through_untouched():
    result = resolve_secrets({"a": "plain value", "b": 5, "c": None}, "qa.yaml")
    assert result.resolved == {"a": "plain value", "b": 5, "c": None}
    assert result.errors == []


def test_resolves_recursively_through_lists_and_nested_dicts(monkeypatch):
    monkeypatch.setenv("NESTED", "value")
    data = {"list": [{"x": "${env:NESTED}"}, "plain"]}
    result = resolve_secrets(data, "qa.yaml")
    assert result.resolved == {"list": [{"x": "value"}, "plain"]}


def test_token_embedded_in_a_longer_string_is_resolved(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "abc")
    result = resolve_secrets({"h": "Bearer ${secret:API_TOKEN}", "u": "${env:API_TOKEN}/${env:API_TOKEN}"}, "qa.yaml")
    assert result.resolved == {"h": "Bearer abc", "u": "abc/abc"}
    assert result.secret_field_paths == {"h"}


def test_missing_embedded_token_is_an_error_not_a_literal(monkeypatch):
    monkeypatch.delenv("MISSING_ONE", raising=False)
    result = resolve_secrets({"h": "Bearer ${secret:MISSING_ONE}"}, "qa.yaml")
    assert len(result.errors) == 1 and result.errors[0].field == "h"
    assert resolve_secrets({"h": "Bearer ${secret:MISSING_ONE}"}, "qa.yaml", allow_unresolved=True).resolved == {
        "h": "Bearer ${secret:MISSING_ONE}"
    }
