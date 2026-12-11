"""G14 resource lifecycle, end-to-end against the fake Widget API."""

import json
from pathlib import Path

import yaml

from vqa.orchestrate import qa_run


SAMPLE_PROJECT_SRC = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _write_lifecycle_project(tmp_path: Path, base_url: str) -> Path:
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    qa_yaml = yaml.safe_load((SAMPLE_PROJECT_SRC / "qa.yaml").read_text(encoding="utf-8"))
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(SAMPLE_SPEC.read_text(encoding="utf-8"), encoding="utf-8")
    qa_yaml["spec"] = str(spec_path.resolve())
    qa_yaml["environments"]["local"]["url"] = base_url
    (project_dir / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")
    (project_dir / "resources.yaml").write_text(
        yaml.safe_dump(
            {"resources": {"widget": {
                "created_by": ["createWidget"], "id": "$.widget_id",
                "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
                "lifecycle": {
                    "update": {
                        "operation": "patchWidget", "path": {"widget_id": "{id}"},
                        "body": {"action": "activate"}, "expect": {"status": 200},
                    },
                    "final_expect": {"status": 200, "body": {"status": "active"}},
                },
            }}}
        ),
        encoding="utf-8",
    )
    return project_dir


def test_lifecycle_create_read_update_delete_and_confirm_absent(tmp_path, live_server, monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    project_dir = _write_lifecycle_project(tmp_path, live_server.base_url)

    qa_run(project_dir, environment="local", pytest_args=["-k", "widget.lifecycle"])
    results = json.loads((project_dir / "results.json").read_text(encoding="utf-8"))["results"]
    result = next(item for item in results if item["rule"] == "G14")
    assert result["status"] == "Pass", result["error"]
    assert [step["name"] for step in result["metadata"]["steps"]] == [
        "create", "read", "update", "read_after_update", "delete", "read_after_delete"
    ]
    assert result["evidence"]["cleanup"] == {"passed": True, "direct_state_verified": True}


def test_lifecycle_detects_false_success_by_direct_reread_and_still_cleans_up(
    tmp_path, live_server, monkeypatch
):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    project_dir = _write_lifecycle_project(tmp_path, live_server.base_url)
    live_server.set_false_success_update(True)

    qa_run(project_dir, environment="local", pytest_args=["-k", "widget.lifecycle"])
    results = json.loads((project_dir / "results.json").read_text(encoding="utf-8"))["results"]
    result = next(item for item in results if item["rule"] == "G14")

    assert result["status"] == "Fail"
    assert result["cause"] == "API behavior"
    assert "read after update" in result["error"]
    assert [step["name"] for step in result["metadata"]["steps"]] == [
        "create", "read", "update", "read_after_update", "cleanup", "read_after_cleanup"
    ]
    assert result["evidence"]["cleanup"] == {"passed": True, "direct_state_verified": True}
