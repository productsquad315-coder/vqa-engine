"""G7 -- cross-tenant isolation, end to end against the fake Widget API's
two recognized tenants. Proves the real wiring (build as tenant A, read as
tenant B, compare against a genuine not-found reference, clean up as tenant
A) works over real HTTP -- the pure comparison logic itself is already
covered by unit tests (test_validation_cross_tenant_check.py).
"""

from pathlib import Path

import pytest
import yaml

from vqa.orchestrate import qa_run

SAMPLE_PROJECT_SRC = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


@pytest.fixture()
def tenant_scoped_project(tmp_path, live_server, monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    monkeypatch.setenv("WIDGET_API_KEY_SECONDARY", "test-secret-value-2")

    project_dir = tmp_path / "project"
    project_dir.mkdir()

    qa_yaml = yaml.safe_load((SAMPLE_PROJECT_SRC / "qa.yaml").read_text(encoding="utf-8"))
    qa_yaml["spec"] = str(SAMPLE_SPEC.resolve())
    qa_yaml["environments"]["local"]["url"] = live_server.base_url
    qa_yaml["environments"]["local"]["secondary_tenant_headers"] = {
        "X-Widget-API-Key": "${secret:WIDGET_API_KEY_SECONDARY}"
    }
    (project_dir / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")

    resources_yaml = yaml.safe_load((SAMPLE_PROJECT_SRC / "resources.yaml").read_text(encoding="utf-8"))
    resources_yaml["resources"]["widget"]["tenant_scoped"] = True
    resources_yaml["resources"]["widget"]["read"] = {"operation": "getWidget", "path": {"widget_id": "{id}"}}
    (project_dir / "resources.yaml").write_text(yaml.safe_dump(resources_yaml), encoding="utf-8")

    # No cases/ or data/ needed -- G7 doesn't touch declared cases, and
    # createWidget's baseline resolves fully from the spec's own examples.
    return project_dir


def test_isolation_holds_produces_a_pass(tenant_scoped_project, live_server):
    exit_code, plan_path, results_path = qa_run(tenant_scoped_project, environment="local", pytest_args=["-k", "cross_tenant"])
    assert exit_code == 0

    import json

    results = json.loads(results_path.read_text(encoding="utf-8"))["results"]
    cross_tenant_results = [r for r in results if r["rule"] == "G7"]
    assert len(cross_tenant_results) == 1
    assert cross_tenant_results[0]["status"] == "Pass"
    assert cross_tenant_results[0]["test_id"] == "widget.cross_tenant_isolation"


def test_a_genuine_leak_is_caught(tenant_scoped_project, live_server):
    live_server.set_tenant_isolation_enabled(False)

    exit_code, plan_path, results_path = qa_run(tenant_scoped_project, environment="local", pytest_args=["-k", "cross_tenant"])
    assert exit_code != 0

    import json

    results = json.loads(results_path.read_text(encoding="utf-8"))["results"]
    cross_tenant_results = [r for r in results if r["rule"] == "G7"]
    assert len(cross_tenant_results) == 1
    assert cross_tenant_results[0]["status"] == "Fail"
    assert "leak" in cross_tenant_results[0]["error"].lower() or "HTTP" in cross_tenant_results[0]["error"]
