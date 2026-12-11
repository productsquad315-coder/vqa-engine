"""The Coverage Gate, end-to-end through the CLI: an operation nothing
covers must fail `qa plan`/`qa run` loudly and cleanly (no traceback), and
`coverage_exceptions` in qa.yaml must be able to opt it out."""

from pathlib import Path

import pytest
import yaml

from vqa.cli import main

_SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "Gap API", "version": "1.0"},
    "paths": {
        "/widgets": {
            "post": {
                "operationId": "createWidget",
                "responses": {"201": {"description": "created"}},
            }
        },
        "/webhooks/register": {
            "post": {
                # No 2xx response declared at all -- G1 skips it, and with no
                # declared case covering it either, this is a real gap.
                "operationId": "registerWebhook",
                "responses": {"400": {"description": "bad request"}},
            }
        },
    },
}


@pytest.fixture()
def project_with_a_coverage_gap(tmp_path):
    (tmp_path / "openapi.json").write_text(__import__("json").dumps(_SPEC), encoding="utf-8")
    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump(
            {
                "spec": "openapi.json",
                "environments": {"local": {"url": "http://127.0.0.1:8000"}},
                "validation_error_status": 422,
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def test_qa_plan_fails_loudly_on_a_coverage_gap(project_with_a_coverage_gap, capsys):
    exit_code = main(["plan", str(project_with_a_coverage_gap)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "registerWebhook" in captured.out
    assert "Traceback" not in captured.out


def test_qa_run_fails_loudly_on_a_coverage_gap(project_with_a_coverage_gap, capsys):
    exit_code = main(["run", str(project_with_a_coverage_gap)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "registerWebhook" in captured.out
    assert "Traceback" not in captured.out


def test_coverage_exceptions_opts_the_operation_out(project_with_a_coverage_gap, capsys):
    qa_yaml_path = project_with_a_coverage_gap / "qa.yaml"
    config = yaml.safe_load(qa_yaml_path.read_text(encoding="utf-8"))
    config["coverage_exceptions"] = ["registerWebhook"]
    qa_yaml_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    exit_code = main(["plan", str(project_with_a_coverage_gap)])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "registerWebhook" not in captured.out
