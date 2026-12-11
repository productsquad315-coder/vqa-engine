"""G19 allowed/forbidden state transitions against the fake Widget API."""

import json
from pathlib import Path

import yaml

from vqa.orchestrate import qa_run


SAMPLE_PROJECT_SRC = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def test_transition_workflow_rechecks_final_state_and_cleans_up(tmp_path, live_server, monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    qa_yaml = yaml.safe_load((SAMPLE_PROJECT_SRC / "qa.yaml").read_text(encoding="utf-8"))
    qa_yaml["spec"] = str(SAMPLE_SPEC.resolve())
    qa_yaml["environments"]["local"]["url"] = live_server.base_url
    (project_dir / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")
    (project_dir / "resources.yaml").write_text(
        yaml.safe_dump(
            {
                "resources": {
                    "widget": {
                        "created_by": ["createWidget"],
                        "id": "$.widget_id",
                        "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
                        "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                    }
                },
                "transitions": [
                    {
                        "resource": "widget",
                        "allowed": {"operation": "patchWidget", "path": {"widget_id": "{id}"}, "body": {"action": "activate"}},
                        "forbidden": {"operation": "patchWidget", "path": {"widget_id": "{id}"}, "body": {"action": "activate"}},
                        "forbidden_status": 409,
                        "final_expect": {"status": 200, "body": {"status": "active"}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    qa_run(project_dir, environment="local", pytest_args=["-k", "widget.transition_0"])
    results = json.loads((project_dir / "results.json").read_text(encoding="utf-8"))["results"]
    result = next(item for item in results if item["rule"] == "G19")
    assert result["status"] == "Pass", result["error"]
    assert result["metadata"]["cleanup_succeeded"] is True
    assert result["evidence"]["cleanup"] == {"passed": True, "direct_state_verified": True}
    assert result["evidence"]["timeline"][-2:] == [
        {"name": "cleanup", "status": 204},
        {"name": "read_after_cleanup", "status": 404},
    ]
