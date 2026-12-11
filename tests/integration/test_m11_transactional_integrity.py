"""G9 -- partial-failure/transactional integrity, end to end against the
fake Widget API. Two outcomes proved, same two-sided shape as G7/G8's
integration tests:

  1. A genuinely-invalid injected override (patchWidget with an action the
     WidgetPatch schema rejects) forces step 2 to fail as expected, then a
     clean retry (no orphaned state -- the widget just stays draft until
     successfully activated) recovers -- Pass.
  2. A MISCONFIGURED injection (an override that's actually valid) is
     itself caught: the engine reports that the "failure" unexpectedly
     succeeded, rather than silently treating it as a real test.
"""

import json
from pathlib import Path

import pytest
import yaml

from vqa.orchestrate import qa_run

SAMPLE_PROJECT_SRC = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _project(tmp_path, live_server, monkeypatch, override_body):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")

    project_dir = tmp_path / "project"
    project_dir.mkdir()

    qa_yaml = yaml.safe_load((SAMPLE_PROJECT_SRC / "qa.yaml").read_text(encoding="utf-8"))
    spec_path = tmp_path / "openapi.json"
    spec = json.loads(SAMPLE_SPEC.read_text(encoding="utf-8"))
    spec["paths"]["/widgets/{widget_id}/repair"] = {
        "post": {
            "operationId": "repairWidget",
            "tags": ["widgets"],
            "parameters": [{"name": "widget_id", "in": "path", "required": True, "schema": {"type": "string"}}],
            "requestBody": {"required": True, "content": {"application/json": {"schema": {
                "type": "object", "properties": {"mode": {"type": "string", "enum": ["normal", "orphan"]}},
                "required": ["mode"],
            }}}},
            "responses": {
                "200": {"description": "ok", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Widget"}}}},
                "404": {"description": "not found", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorEnvelope"}}}},
                "500": {"description": "partial failure", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorEnvelope"}}}},
            },
        }
    }
    spec["paths"]["/widgets/{widget_id}/state"] = {
        "get": {
            "operationId": "getWidgetState",
            "tags": ["widgets"],
            "parameters": [{"name": "widget_id", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"description": "state", "content": {"application/json": {"schema": {
                "type": "object", "properties": {"orphaned": {"type": "boolean"}}, "required": ["orphaned"]
            }}}}},
        }
    }
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    qa_yaml["spec"] = str(spec_path.resolve())
    qa_yaml["environments"]["local"]["url"] = live_server.base_url
    (project_dir / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")

    (project_dir / "resources.yaml").write_text(
        yaml.safe_dump(
            {
                "resources": {
                    "widget": {
                        "created_by": ["createWidget"],
                        "id": "$.widget_id",
                        "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                    }
                },
                "fixtures": {
                    "widget": ["createWidget"],
                    "active_widget": [
                        "createWidget",
                        {
                            "operation": "patchWidget",
                            "path": {"widget_id": "<fixture:widget>"},
                            "body": {"action": "activate"},
                        },
                    ],
                },
                "transactional_integrity": {
                    "active_widget": {"after_step": 0, "override": {"body": override_body}},
                },
            }
        ),
        encoding="utf-8",
    )
    return project_dir


def _g9_result(results_path):
    results = json.loads(results_path.read_text(encoding="utf-8"))["results"]
    matches = [r for r in results if r["rule"] == "G9"]
    assert len(matches) == 1
    return matches[0]


def test_a_genuinely_invalid_injection_recovers_cleanly_on_retry(tmp_path, live_server, monkeypatch):
    project_dir = _project(tmp_path, live_server, monkeypatch, override_body={"action": "not_a_real_action"})
    qa_run(project_dir, environment="local", pytest_args=["-k", "partial_failure"])
    results_path = project_dir / "results.json"
    result = _g9_result(results_path)
    assert result["status"] == "Pass", result["error"]


def test_a_misconfigured_injection_that_is_actually_valid_is_caught(tmp_path, live_server, monkeypatch):
    # "activate" is a genuinely valid WidgetPatch action -- this override
    # was supposed to be invalid and isn't, which is itself a reportable
    # problem (a misconfigured resources.yaml), not a silent false Pass.
    project_dir = _project(tmp_path, live_server, monkeypatch, override_body={"action": "activate"})
    qa_run(project_dir, environment="local", pytest_args=["-k", "partial_failure"])
    results_path = project_dir / "results.json"
    result = _g9_result(results_path)
    assert result["status"] == "Fail"
    assert "unexpectedly SUCCEEDED" in result["error"]


def test_orphaned_side_effect_is_caught_by_post_recovery_state_check(tmp_path, live_server, monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    project_dir = _project(tmp_path, live_server, monkeypatch, override_body={"mode": "orphan"})
    resources = yaml.safe_load((project_dir / "resources.yaml").read_text(encoding="utf-8"))
    resources["fixtures"]["repairable_widget"] = [
        "createWidget",
        {"operation": "repairWidget", "path": {"widget_id": "<fixture:widget>"}, "body": {"mode": "normal"}},
    ]
    resources["transactional_integrity"]["repairable_widget"] = {
        "after_step": 0,
        "override": {"body": {"mode": "orphan"}},
        "state_check": {
            "operation": "getWidgetState",
            "path": {"widget_id": "<fixture:widget>"},
            "expect": {"status": 200, "body": {"orphaned": False}},
        },
    }
    (project_dir / "resources.yaml").write_text(yaml.safe_dump(resources), encoding="utf-8")

    qa_run(project_dir, environment="local", pytest_args=["-k", "repairable_widget"])
    result = _g9_result(project_dir / "results.json")
    assert result["status"] == "Fail"
    assert "post-recovery state check" in result["error"]
    assert result["cause"] == "API behavior"
    assert result["evidence"]["direct_state_check"] == {
        "configured": True, "status": 200, "passed": False,
    }
    assert result["evidence"]["cleanup"]["passed"] is True
