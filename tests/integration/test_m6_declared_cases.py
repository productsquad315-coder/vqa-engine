"""M6 integration tests: declared cases executed end-to-end against the live
fake server (which now enforces the API-key auth the auth.yaml cases probe)."""

import json

from vqa.config import load_qa_project
from vqa.orchestrate import qa_run
from vqa.plan import build_plan


def test_auth_case_expands_to_one_test_per_non_health_operation(widget_project, live_server):
    project = load_qa_project(widget_project)
    plan = build_plan(project, "local")
    expanded_ids = {t.test_id for t in plan.tests if t.test_id.startswith("case.auth.missing_api_key_is_rejected.")}
    assert expanded_ids == {
        "case.auth.missing_api_key_is_rejected.createWidget",
        "case.auth.missing_api_key_is_rejected.getWidget",
        "case.auth.missing_api_key_is_rejected.patchWidget",
        "case.auth.missing_api_key_is_rejected.deleteWidget",
        "case.auth.missing_api_key_is_rejected.getWidgetAudit",
    }
    assert not any("healthCheck" in tid for tid in expanded_ids)


def test_qa_run_executes_declared_cases_with_correct_pass_fail(widget_project, live_server):
    exit_code, plan_path, results_path = qa_run(widget_project, environment="local", pytest_args=["-k", "case"])
    data = json.loads(results_path.read_text(encoding="utf-8"))
    by_id = {r["test_id"]: r for r in data["results"]}

    assert len(by_id) == 6
    for op in ("createWidget", "getWidget", "patchWidget", "deleteWidget", "getWidgetAudit"):
        test_id = f"case.auth.missing_api_key_is_rejected.{op}"
        # The fake server's auth behavior matches the case's *expectation*
        # (401), but 401 isn't a status the sample spec declares for these
        # operations -- so G4's contract check correctly fails it (contract
        # failures outrank expectation matches in the classifier). This is
        # exactly why this case is marked source: "guess -- confirm with
        # dev": the behavior is real but not spec-declared.
        assert by_id[test_id]["status"] == "Fail"
        assert by_id[test_id]["actual_status"] == 401
        assert "Unknown response http status: 401" in by_id[test_id]["error"]

    workflow_result = by_id["case.auth.activate_an_already_active_widget"]
    assert workflow_result["status"] == "Pass", workflow_result["error"]
    assert workflow_result["metadata"]["saved_values"]
    assert workflow_result["evidence"]["cleanup"]["passed"] is True
    assert workflow_result["evidence"]["first_failing_step"] is None
    assert all(step["expectation"] is not None for step in workflow_result["metadata"]["steps"])
    assert all(step["expectation_source"] for step in workflow_result["metadata"]["steps"])
    assert all(step["contract_check"]["passed"] for step in workflow_result["metadata"]["steps"])
    # the final step's 409 CONFLICT_WIDGET_ALREADY_ACTIVE is what the case declares
    assert workflow_result["response"]["status"] == 409


def test_workflow_case_cleans_up_the_widget_it_created(widget_project, live_server):
    from fake_widget_api.app import _widgets

    exit_code, _, results_path = qa_run(widget_project, environment="local", pytest_args=["-k", "activate_an_already_active"])
    data = json.loads(results_path.read_text(encoding="utf-8"))
    result = data["results"][0]
    widget_id = result["metadata"]["saved_values"]["id"]
    assert _widgets[widget_id]["status"] == "deleted"
