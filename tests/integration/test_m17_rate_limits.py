import json
from pathlib import Path

import yaml

from vqa.orchestrate import qa_run

SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _project(tmp_path, live_server, monkeypatch, mode):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    project = tmp_path / "project"; project.mkdir()
    spec = json.loads(SAMPLE_SPEC.read_text(encoding="utf-8"))
    spec["paths"]["/rate-limit"] = {"get": {"operationId": "rateLimitProbe", "parameters": [{"name":"mode","in":"query","schema":{"type":"string"}}], "responses": {"200":{"description":"ok"},"429":{"description":"limited"}}}}
    spec_path = tmp_path / "openapi.json"; spec_path.write_text(json.dumps(spec), encoding="utf-8")
    qa = yaml.safe_load((SAMPLE_PROJECT / "qa.yaml").read_text(encoding="utf-8")); qa["spec"] = str(spec_path); qa["environments"]["local"]["url"] = live_server.base_url
    qa["rate_limits"] = [{"operation":"rateLimitProbe","query":{"mode":mode},"retry_attempts":1,"retry_statuses":[200]}]
    (project / "qa.yaml").write_text(yaml.safe_dump(qa), encoding="utf-8")
    return project


def _run(project):
    qa_run(project, environment="local", pytest_args=["-k", "rate_limit"])
    return next(r for r in json.loads((project / "results.json").read_text())["results"] if r["rule"] == "G17")


def test_429_with_retry_after_recovers(tmp_path, live_server, monkeypatch):
    assert _run(_project(tmp_path, live_server, monkeypatch, "recover"))["status"] == "Pass"


def test_429_without_retry_after_fails(tmp_path, live_server, monkeypatch):
    result = _run(_project(tmp_path, live_server, monkeypatch, "missing_header"))
    assert result["status"] == "Fail" and "omitted Retry-After" in result["error"]


def test_retry_that_remains_throttled_fails(tmp_path, live_server, monkeypatch):
    result = _run(_project(tmp_path, live_server, monkeypatch, "stuck"))
    assert result["status"] == "Fail" and "retry returned HTTP 429" in result["error"]
