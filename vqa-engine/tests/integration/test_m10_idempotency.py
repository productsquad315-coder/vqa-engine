"""G8 -- idempotency/repeat-action, end to end against the fake Widget API.

Two outcomes proved, same shape as the G7 integration test: a resource
that genuinely rejects a repeat call (deleteWidget -- deleting an
already-deleted widget returns 409 CONFLICT_WIDGET_DELETED) produces a
Pass, and an operation the fake server does NOT protect against duplicates
(createWidget -- happily creates a second widget) produces a correctly-
diagnosed Fail naming the mismatch, not a silent false Pass.
"""

import json
from pathlib import Path

import pytest
import yaml

from vqa.orchestrate import qa_run

SAMPLE_PROJECT_SRC = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


@pytest.fixture()
def idempotency_project(tmp_path, live_server, monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")

    project_dir = tmp_path / "project"
    project_dir.mkdir()

    qa_yaml = yaml.safe_load((SAMPLE_PROJECT_SRC / "qa.yaml").read_text(encoding="utf-8"))
    qa_yaml["spec"] = str(SAMPLE_SPEC.resolve())
    qa_yaml["environments"]["local"]["url"] = live_server.base_url
    qa_yaml["idempotency_conflict_status"] = 409
    (project_dir / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")

    (project_dir / "resources.yaml").write_text(
        (SAMPLE_PROJECT_SRC / "resources.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    # No cases/ -- irrelevant to this test and would otherwise dedup
    # patchWidget's G8 case via the "activate an already active widget"
    # declared case (see test_plan_idempotency_dedup.py for that behavior).
    return project_dir


def _g8_result(results_path, operation_id):
    results = json.loads(results_path.read_text(encoding="utf-8"))["results"]
    matches = [r for r in results if r["rule"] == "G8" and r["operation_id"] == operation_id]
    assert len(matches) == 1, f"expected exactly one G8 result for {operation_id}, got {len(matches)}"
    return matches[0]


def test_a_genuinely_conflicting_repeat_call_produces_a_pass(idempotency_project, live_server):
    exit_code, plan_path, results_path = qa_run(
        idempotency_project, environment="local", pytest_args=["-k", "deleteWidget.repeat_call"]
    )
    result = _g8_result(results_path, "deleteWidget")
    assert result["status"] == "Pass"
    assert result["expected_status"] == 409
    assert result["actual_status"] == 409
    assert result["metadata"]["first_call"]["status"] == 204


def test_a_non_idempotent_operation_produces_a_correctly_diagnosed_fail(idempotency_project, live_server):
    exit_code, plan_path, results_path = qa_run(
        idempotency_project, environment="local", pytest_args=["-k", "createWidget.repeat_call"]
    )
    result = _g8_result(results_path, "createWidget")
    assert result["status"] == "Fail"
    assert result["actual_status"] == 201  # the fake server happily created a second widget
    assert "409" in result["error"] and "201" in result["error"]
