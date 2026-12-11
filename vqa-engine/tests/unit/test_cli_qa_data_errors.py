"""Regression test: `qa plan`/`qa run` used to crash with a raw, uncaught
traceback if a data/*.yaml file referenced a missing secret (a gap that
only became reachable once QA data files gained ${secret:...} support).
Both must report it the same clean way `qa lint` reports every other
config problem: a message naming the file/field, and exit code 1."""

from pathlib import Path

import pytest
import yaml

from vqa.cli import main

SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


@pytest.fixture()
def project_with_missing_secret(tmp_path, monkeypatch):
    monkeypatch.delenv("SOME_MISSING_SECRET", raising=False)
    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump(
            {
                "spec": str(SAMPLE_SPEC),
                "environments": {"local": {"url": "http://127.0.0.1:8000"}},
                "validation_error_status": 422,
            }
        ),
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "common.yaml").write_text(
        yaml.safe_dump({"createWidget": {"body.app_id": "${secret:SOME_MISSING_SECRET}"}}),
        encoding="utf-8",
    )
    return tmp_path


def test_qa_plan_reports_missing_qa_data_secret_cleanly(project_with_missing_secret, capsys):
    exit_code = main(["plan", str(project_with_missing_secret)])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "SOME_MISSING_SECRET" in captured.out
    assert "data/common.yaml" in captured.out
    assert "Traceback" not in captured.out


def test_qa_run_reports_missing_qa_data_secret_cleanly(project_with_missing_secret, capsys):
    exit_code = main(["run", str(project_with_missing_secret)])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "SOME_MISSING_SECRET" in captured.out
    assert "Traceback" not in captured.out
