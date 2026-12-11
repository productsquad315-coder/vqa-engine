"""M4 integration tests: execution layer against a live fake server.

Mirrors the build doc's M4 acceptance checks: a G1 happy-path test creates
and cleans up its resource; secrets never appear in results.json in
plaintext; a deliberately-failing test still triggers cleanup of what it
created before failing.
"""

import json

from vqa.baseline import load_qa_data
from vqa.config import load_qa_project
from vqa.execution.bindings import generate_run_id
from vqa.execution.transport import Transport
from vqa.execution.runner import run_test
from vqa.orchestrate import qa_run
from vqa.plan import build_plan
from datetime import datetime, timezone

from fake_widget_api.app import _widgets  # noqa: E402  (test-only introspection)


def _run_context(widget_project, live_server):
    project = load_qa_project(widget_project)
    qa_data = load_qa_data(project.project_dir, "local")
    run_id = generate_run_id("local", datetime.now(timezone.utc))
    return project, qa_data, run_id


def test_g1_happy_path_creates_and_cleans_up_a_widget(widget_project, live_server):
    project, qa_data, run_id = _run_context(widget_project, live_server)
    plan = build_plan(project, "local")
    test_def = next(t for t in plan.tests if t.test_id == "createWidget.happy")

    env = project.qa_config.environments["local"]
    with Transport(live_server.base_url) as transport:
        result = run_test(
            test_def.to_json_dict(),
            project.contract,
            project.resources,
            qa_data,
            transport,
            run_id,
            project.qa_config.sensitive_fields,
            extra_headers=env.headers,
        )

    assert result.status == "Pass"
    widget_id = result.response["body"]["widget_id"]
    # ScendQR-style soft delete: the widget still exists, but as "deleted", not gone.
    assert _widgets[widget_id]["status"] == "deleted"


def test_no_leftover_unredacted_secrets_in_results_json(widget_project, live_server):
    exit_code, plan_path, results_path = qa_run(widget_project, environment="local", pytest_args=["-k", "happy"])
    assert exit_code == 0

    raw = results_path.read_text(encoding="utf-8")
    assert "test-secret-value" not in raw
    assert "***REDACTED***" in raw  # confirms redaction actually ran, not just omission

    data = json.loads(raw)
    assert len(data["results"]) == 6
    assert all(r["status"] == "Pass" for r in data["results"])


def test_deliberately_failing_test_still_triggers_cleanup(widget_project, live_server):
    project, qa_data, run_id = _run_context(widget_project, live_server)
    plan = build_plan(project, "local")
    base_test = next(t for t in plan.tests if t.test_id == "patchWidget.happy").to_json_dict()

    # An illegal transition: a freshly-built widget is "draft", so "deactivate"
    # is rejected (409) -- but this test still (wrongly) expects the happy
    # 200, so it will be classified as Fail.
    failing_test = dict(base_test)
    failing_test["request"] = dict(base_test["request"])
    failing_test["request"]["body"] = {"action": "deactivate"}

    env = project.qa_config.environments["local"]
    with Transport(live_server.base_url) as transport:
        result = run_test(
            failing_test,
            project.contract,
            project.resources,
            qa_data,
            transport,
            run_id,
            project.qa_config.sensitive_fields,
            extra_headers=env.headers,
        )

    assert result.status == "Fail"
    widget_id = result.request["path"]["widget_id"]
    # Cleanup must have run despite the failure: the fixture-built widget is
    # deleted, not left dangling.
    assert _widgets[widget_id]["status"] == "deleted"
