"""Covers a real gap found during ScendQR pilot testing: data/common.yaml
and data/env/<env>.yaml previously had no way to reference a secret, so a
field needing a DIFFERENT credential than the environment's own default
headers (e.g. onboardTenant's X-ScendQR-Onboarding-Key) had no way to get
one without writing it in plaintext.
"""

from pathlib import Path

import pytest
import yaml

from vqa.baseline import QADataError, load_qa_data


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_secret_token_in_common_yaml_resolves(tmp_path, monkeypatch):
    monkeypatch.setenv("ONBOARDING_KEY", "shh")
    _write(
        tmp_path / "data" / "common.yaml",
        {"onboardTenant": {"header.X-ScendQR-Onboarding-Key": "${secret:ONBOARDING_KEY}"}},
    )
    qa_data = load_qa_data(tmp_path, "qa")
    assert qa_data.common["onboardTenant"]["header.X-ScendQR-Onboarding-Key"] == "shh"


def test_env_token_in_env_specific_yaml_resolves(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_VALUE", "resolved")
    _write(tmp_path / "data" / "env" / "qa.yaml", {"createWidget": {"body.app_id": "${env:SOME_VALUE}"}})
    qa_data = load_qa_data(tmp_path, "qa")
    assert qa_data.env["createWidget"]["body.app_id"] == "resolved"


def test_malformed_data_yaml_raises_a_clean_error_not_a_traceback(tmp_path):
    path = tmp_path / "data" / "common.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not: valid: yaml: [\n", encoding="utf-8")
    with pytest.raises(QADataError, match="not valid YAML"):
        load_qa_data(tmp_path, "qa")


def test_missing_secret_raises_a_clear_error_naming_the_file_and_field(tmp_path, monkeypatch):
    monkeypatch.delenv("MISSING_ONE", raising=False)
    _write(tmp_path / "data" / "common.yaml", {"op": {"header.X": "${secret:MISSING_ONE}"}})
    with pytest.raises(QADataError) as exc_info:
        load_qa_data(tmp_path, "qa")
    message = str(exc_info.value)
    assert "data/common.yaml" in message
    assert "MISSING_ONE" in message


def test_plain_values_are_unaffected(tmp_path):
    _write(tmp_path / "data" / "common.yaml", {"createWidget": {"body.app_id": "plain_value"}})
    qa_data = load_qa_data(tmp_path, "qa")
    assert qa_data.common["createWidget"]["body.app_id"] == "plain_value"


def test_no_data_files_at_all_is_fine(tmp_path):
    qa_data = load_qa_data(tmp_path, "qa")
    assert qa_data.common == {}
    assert qa_data.env == {}
