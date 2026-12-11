"""Covers the feedback from the ScendQR pilot: re-exporting credentials in
every new terminal session is real friction. A project-local `.secrets.yaml`
file lets a QA engineer set them once; an actual environment variable always
wins if both are present.
"""

from pathlib import Path

import pytest
import yaml

from vqa.config import (
    LocalSecretsError,
    is_gitignored,
    load_local_secrets,
    load_qa_project,
)
from vqa.config.secrets import resolve_secrets

SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def test_load_local_secrets_reads_a_flat_mapping(tmp_path):
    (tmp_path / ".secrets.yaml").write_text(yaml.safe_dump({"A_KEY": "a-value"}), encoding="utf-8")
    secrets = load_local_secrets(tmp_path)
    assert secrets == {"A_KEY": "a-value"}


def test_load_local_secrets_returns_empty_dict_when_file_absent(tmp_path):
    assert load_local_secrets(tmp_path) == {}


def test_load_local_secrets_rejects_non_string_values(tmp_path):
    (tmp_path / ".secrets.yaml").write_text(yaml.safe_dump({"A_KEY": 123}), encoding="utf-8")
    with pytest.raises(LocalSecretsError):
        load_local_secrets(tmp_path)


def test_load_local_secrets_rejects_malformed_yaml_cleanly(tmp_path):
    (tmp_path / ".secrets.yaml").write_text("not: valid: yaml: [\n", encoding="utf-8")
    with pytest.raises(LocalSecretsError, match="not valid YAML"):
        load_local_secrets(tmp_path)


def test_resolve_secrets_falls_back_to_local_secrets_when_env_var_unset(monkeypatch):
    monkeypatch.delenv("SOME_KEY", raising=False)
    result = resolve_secrets({"a": "${secret:SOME_KEY}"}, "qa.yaml", {"SOME_KEY": "from-file"})
    assert result.resolved == {"a": "from-file"}
    assert result.errors == []


def test_resolve_secrets_env_var_wins_over_local_secrets_file(monkeypatch):
    monkeypatch.setenv("SOME_KEY", "from-env")
    result = resolve_secrets({"a": "${secret:SOME_KEY}"}, "qa.yaml", {"SOME_KEY": "from-file"})
    assert result.resolved == {"a": "from-env"}


def test_resolve_secrets_still_errors_when_missing_from_both(monkeypatch):
    monkeypatch.delenv("SOME_KEY", raising=False)
    result = resolve_secrets({"a": "${secret:SOME_KEY}"}, "qa.yaml", {})
    assert len(result.errors) == 1
    assert ".secrets.yaml" in result.errors[0].message


def test_is_gitignored_true_when_pattern_present(tmp_path):
    (tmp_path / ".secrets.yaml").write_text("A: b", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(".secrets.yaml\n", encoding="utf-8")
    assert is_gitignored(tmp_path) is True


def test_is_gitignored_false_when_no_gitignore_at_all(tmp_path):
    (tmp_path / ".secrets.yaml").write_text("A: b", encoding="utf-8")
    assert is_gitignored(tmp_path) is False


def test_is_gitignored_none_when_no_secrets_file(tmp_path):
    assert is_gitignored(tmp_path) is None


def test_load_qa_project_resolves_secret_from_local_secrets_file(tmp_path, monkeypatch):
    monkeypatch.delenv("MY_API_KEY", raising=False)
    (tmp_path / ".secrets.yaml").write_text(yaml.safe_dump({"MY_API_KEY": "the-real-key"}), encoding="utf-8")
    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump(
            {
                "spec": str(SAMPLE_SPEC),
                "environments": {"local": {"url": "http://127.0.0.1:8000", "headers": {"X-Key": "${secret:MY_API_KEY}"}}},
                "validation_error_status": 422,
            }
        ),
        encoding="utf-8",
    )
    project = load_qa_project(tmp_path)
    assert project.qa_config.environments["local"].headers["X-Key"] == "the-real-key"
