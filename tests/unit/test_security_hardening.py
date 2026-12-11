"""Security regressions: child environments, argv hygiene, repr hygiene,
secrets-file exposure, and URL-bearing response headers."""

from __future__ import annotations

import subprocess
import sys

import pytest

from vqa.config import EnvironmentConfig, ExternalIntegrationDef, QAConfig
from vqa.config.local_secrets import LocalSecretsError, load_local_secrets
from vqa.execution.redact import REDACTED, redact_response_headers
from vqa.integrations.runner import run_integration


def _project(tmp_path, secret_values=None):
    return type("Project", (), {
        "project_dir": tmp_path,
        "secret_values": secret_values or {},
        "qa_config": QAConfig(environments={"local": EnvironmentConfig(url="http://127.0.0.1:9")}),
    })()


def _writer(tmp_path, body: str):
    path = tmp_path / "writer.py"
    path.write_text(
        "import os, pathlib, sys\n" + body +
        "pathlib.Path(sys.argv[1]).write_text('<testsuite name=\"t\"><testcase name=\"ok\"/></testsuite>')\n",
        encoding="utf-8",
    )
    return path


def test_integration_child_gets_only_listed_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_CLOUD_API_KEY", "parent-only-secret")
    seen = tmp_path / "seen.txt"
    writer = _writer(tmp_path, f"pathlib.Path({str(seen)!r}).write_text(repr(sorted(os.environ)))\n")
    definition = ExternalIntegrationDef(
        name="t", command=[sys.executable, str(writer), "{output}"], env={"TOOL_TOKEN": "listed-value"},
    )

    run = run_integration(definition, _project(tmp_path), "local", tmp_path / "run")

    assert run.failed is False
    names = seen.read_text(encoding="utf-8")
    assert "TOOL_TOKEN" in names
    assert "SOME_CLOUD_API_KEY" not in names


def test_secret_in_command_line_is_refused(tmp_path):
    writer = _writer(tmp_path, "")
    definition = ExternalIntegrationDef(
        name="t", command=[sys.executable, str(writer), "{output}", "--token=hunter2-hunter2"],
    )
    project = _project(tmp_path, {"hunter2-hunter2": "${secret:T}"})

    run = run_integration(definition, project, "local", tmp_path / "run")

    assert run.failed is True
    assert "command line" in run.results[0].error
    assert "hunter2" not in run.results[0].error


@pytest.mark.parametrize("value", ["--output=/etc/x", "a\nb"])
def test_placeholder_values_cannot_smuggle_options_or_line_breaks(tmp_path, value):
    writer = _writer(tmp_path, "")
    definition = ExternalIntegrationDef(name="t", command=[sys.executable, str(writer), "{output}", "{base_url}"])
    project = type("Project", (), {
        "project_dir": tmp_path, "secret_values": {},
        "qa_config": QAConfig(environments={"local": EnvironmentConfig(url=value)}),
    })()

    run = run_integration(definition, project, "local", tmp_path / "run")

    assert run.failed is True
    assert "refusing to run" in run.results[0].error


def test_secrets_file_that_git_would_commit_is_refused(tmp_path):
    if subprocess.run(["git", "--version"], capture_output=True).returncode != 0:
        pytest.skip("git not available")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".secrets.yaml").write_text("A: some-long-value\n", encoding="utf-8")

    with pytest.raises(LocalSecretsError, match="not gitignored"):
        load_local_secrets(tmp_path)

    (tmp_path / ".gitignore").write_text(".secrets.yaml\n", encoding="utf-8")
    assert load_local_secrets(tmp_path) == {"A": "some-long-value"}

    subprocess.run(["git", "-C", str(tmp_path), "add", "-f", ".secrets.yaml"], check=True)
    with pytest.raises(LocalSecretsError, match="tracked by git"):
        load_local_secrets(tmp_path)


def test_secrets_outside_a_repository_still_load(tmp_path):
    (tmp_path / ".secrets.yaml").write_text("A: some-long-value\n", encoding="utf-8")
    assert load_local_secrets(tmp_path) == {"A": "some-long-value"}


def test_environment_config_repr_hides_header_values():
    config = EnvironmentConfig(url="http://x", headers={"Authorization": "Bearer abc-very-secret"})
    assert "abc-very-secret" not in repr(config)
    assert "Authorization" in repr(config)


def test_response_location_header_masks_sensitive_query_values():
    headers = redact_response_headers(
        {"Location": "/me?token=abc123456&page=2", "X-Other": "token=keep"}, [],
    )
    assert headers["Location"] == f"/me?token={REDACTED}&page=2"
    assert headers["X-Other"] == "token=keep"


def test_env_values_that_look_like_credentials_are_masked_but_urls_are_not(monkeypatch):
    from vqa.config.secrets import resolve_secrets

    monkeypatch.setenv("VQA_T_PW", "p4ssw0rd-long")
    monkeypatch.setenv("VQA_T_URL", "https://example.test/api")
    monkeypatch.setenv("VQA_T_FLAG", "on")
    resolution = resolve_secrets(
        {"a": "${env:VQA_T_PW}", "b": "${env:VQA_T_URL}", "c": "${env:VQA_T_FLAG}"}, "qa.yaml",
    )
    assert resolution.secret_values == {"p4ssw0rd-long": "${env:VQA_T_PW}"}


def test_header_values_with_line_breaks_are_refused_without_echoing_them():
    from vqa.execution.request_exec import RequestConstructionError, validate_headers

    validate_headers({"X-Fine": "value", "Accept": "application/json"})
    with pytest.raises(RequestConstructionError) as caught:
        validate_headers({"X-Api-Key": "abc" + chr(13) + chr(10) + "X-Injected: 1"})
    assert "abc" not in str(caught.value)
    with pytest.raises(RequestConstructionError):
        validate_headers({"Bad Name": "v"})


# -- the model never receives a value the project knows is a secret ------------------------


