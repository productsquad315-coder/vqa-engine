"""G21 follows an explicit OpenAPI response link against the local service."""

import json
from pathlib import Path

import yaml

from vqa.orchestrate import qa_run


SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def test_openapi_link_create_then_read_passes_and_cleans_up(tmp_path, live_server, monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    project = tmp_path / "project"; project.mkdir()
    spec = json.loads(SAMPLE_SPEC.read_text(encoding="utf-8"))
    spec["paths"]["/widgets"]["post"]["responses"]["201"]["links"] = {
        "getCreatedWidget": {
            "operationId": "getWidget",
            "parameters": {"widget_id": "$response.body#/widget_id"},
        }
    }
    spec_path = tmp_path / "openapi.json"; spec_path.write_text(json.dumps(spec), encoding="utf-8")
    qa = yaml.safe_load((SAMPLE_PROJECT / "qa.yaml").read_text(encoding="utf-8"))
    qa["spec"] = str(spec_path); qa["environments"]["local"]["url"] = live_server.base_url
    (project / "qa.yaml").write_text(yaml.safe_dump(qa), encoding="utf-8")
    # A generated create→read link is executable only when Govi Testing Engine has reviewed
    # ownership and cleanup for the created resource.
    (project / "resources.yaml").write_text(
        (SAMPLE_PROJECT / "resources.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    qa_run(project, environment="local", pytest_args=["-k", "openapi_link"])

    results = json.loads((project / "results.json").read_text(encoding="utf-8"))["results"]
    [result] = [item for item in results if item["rule"] == "G21"]
    assert result["status"] == "Pass"
    assert [step["operation_id"] for step in result["metadata"]["steps"]] == ["createWidget", "getWidget"]
