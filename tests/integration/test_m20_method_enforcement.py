"""G20 against the local HTTP service, not only the execution stub."""

import json
from pathlib import Path

import yaml

from vqa.orchestrate import qa_run


SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def test_undeclared_method_is_rejected_by_a_real_local_service(tmp_path, live_server, monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    project = tmp_path / "project"
    project.mkdir()
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(SAMPLE_SPEC.read_text(encoding="utf-8"), encoding="utf-8")
    qa = yaml.safe_load((SAMPLE_PROJECT / "qa.yaml").read_text(encoding="utf-8"))
    qa["spec"] = str(spec_path)
    qa["environments"]["local"]["url"] = live_server.base_url
    # getWidget is GET /widgets/{widget_id}; POST on that exact path is not
    # declared by the FastAPI service and must be rejected before any write.
    qa["method_enforcement"] = [{
        "operation": "getWidget", "method": "POST", "expected_status": 405,
        "path": {"widget_id": "method-probe-never-created"},
    }]
    (project / "qa.yaml").write_text(yaml.safe_dump(qa), encoding="utf-8")

    qa_run(project, environment="local", pytest_args=["-k", "method_enforcement"])

    results = json.loads((project / "results.json").read_text(encoding="utf-8"))["results"]
    [result] = [result for result in results if result["rule"] == "G20"]
    assert result["status"] == "Pass"
    assert result["actual_status"] == 405
