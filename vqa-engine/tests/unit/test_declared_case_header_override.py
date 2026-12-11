"""Covers a real gap found while authoring ScendQR pilot cases: declared
cases could REMOVE a header (`remove_headers`) but had no way to override
one to a specific (e.g. deliberately wrong) value -- needed for a case like
"invalid API key is rejected", as opposed to "missing API key is rejected".
"""

from pathlib import Path

import pytest

from vqa.config import load_qa_project

SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"


@pytest.fixture(autouse=True)
def _widget_api_key(monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")


def test_single_case_header_override_wins_over_baseline(tmp_path, monkeypatch):
    import yaml

    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    spec_path = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"
    (project_dir / "qa.yaml").write_text(
        yaml.safe_dump(
            {
                "spec": str(spec_path),
                "environments": {"local": {"url": "http://127.0.0.1:8000"}},
                "validation_error_status": 422,
            }
        ),
        encoding="utf-8",
    )
    cases_dir = project_dir / "cases"
    cases_dir.mkdir()
    (cases_dir / "auth.yaml").write_text(
        yaml.safe_dump(
            [
                {
                    "name": "invalid api key is rejected",
                    "operation": "healthCheck",
                    "headers": {"X-Widget-API-Key": "not-a-real-key"},
                    "expect": {"status": 401},
                }
            ]
        ),
        encoding="utf-8",
    )

    from vqa.plan import build_plan

    project = load_qa_project(project_dir)
    plan = build_plan(project, "local")
    test = next(t for t in plan.tests if t.rule == "declared_case")
    assert test.request["headers"]["X-Widget-API-Key"] == "not-a-real-key"


def test_workflow_step_header_override():
    from vqa.baseline import QAData
    from vqa.config import ResourcesConfig
    from vqa.contract import load_contract
    from vqa.execution.transport import Response
    from vqa.validation.workflow import run_workflow

    contract = load_contract(Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json")

    captured = {}

    def fake_send(operation, request):
        captured["headers"] = request["headers"]
        return Response(200, {}, {"status": "ok"}, 1)

    steps = [{"operation": "healthCheck", "headers": {"X-Widget-API-Key": "bad-key"}}]
    run_workflow(
        steps,
        contract,
        ResourcesConfig(),
        QAData(),
        fake_send,
        "run-1",
        extra_headers={"X-Widget-API-Key": "real-key"},
    )
    assert captured["headers"]["X-Widget-API-Key"] == "bad-key"
