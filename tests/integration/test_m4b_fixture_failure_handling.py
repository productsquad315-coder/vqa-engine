"""Regression test for a real bug found while pilot-testing against the live
ScendQR API: when a FIXTURE's own underlying call fails in a way that means
its resource id can't be extracted (e.g. the create call itself errored, or
-- as reproduced here -- the `id` JSONPath is simply wrong), the engine used
to crash with a raw, uncaught traceback instead of reporting the test as
Blocked. A fixture failing to build is a setup problem, not evidence the
operation under test is broken, and must never crash the run.
"""

from vqa.baseline import load_qa_data
from vqa.config import ResourcesConfig, load_qa_project
from vqa.execution.runner import run_test
from vqa.execution.bindings import generate_run_id
from vqa.execution.transport import Transport
from vqa.plan import build_plan
from datetime import datetime, timezone


def test_broken_fixture_reports_blocked_not_a_crash(widget_project, live_server):
    project = load_qa_project(widget_project)
    qa_data = load_qa_data(project.project_dir, "local")
    run_id = generate_run_id("local", datetime.now(timezone.utc))

    # Deliberately point the "widget" resource's id pointer at a field that
    # will never be in createWidget's response, so building the "widget"
    # fixture always fails to extract an id.
    broken_resources = ResourcesConfig.model_validate(
        {
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.this_field_does_not_exist",
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                }
            },
            "fixtures": {"widget": ["createWidget"]},
            "bind": {"path.widget_id": "widget"},
        }
    )

    plan = build_plan(project, "local")
    test_def = next(t for t in plan.tests if t.test_id == "getWidget.happy").to_json_dict()

    env = project.qa_config.environments["local"]
    with Transport(live_server.base_url) as transport:
        result = run_test(
            test_def,
            project.contract,
            broken_resources,
            qa_data,
            transport,
            run_id,
            project.qa_config.sensitive_fields,
            extra_headers=env.headers,
        )

    assert result.status == "Blocked"
    assert "fixture" in result.error.lower()
    assert "this_field_does_not_exist" in result.error
