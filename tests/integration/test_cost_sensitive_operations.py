"""A `cost_sensitive_operations` entry in qa.yaml blocks that operation
unconditionally -- even in a full, non-read-only run where resources.yaml
already owns it and would otherwise let it execute for real."""

import json

import yaml

from vqa.orchestrate import qa_run_full


def test_a_cost_sensitive_operation_stays_blocked_with_writes_allowed(widget_project, live_server):
    qa_yaml = yaml.safe_load((widget_project / "qa.yaml").read_text(encoding="utf-8"))
    qa_yaml["cost_sensitive_operations"] = [
        {"operation_id": "createWidget", "reason": "calls a paid model"},
    ]
    (widget_project / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")

    # read_only=False: writes are allowed project-wide; the cost flag must
    # still block createWidget on its own, with no request ever sent.
    result = qa_run_full(widget_project, environment="local")

    payload = json.loads(result.results_path.read_text(encoding="utf-8"))
    create_results = [r for r in payload["results"] if r["operation_id"] == "createWidget"]

    assert create_results
    assert all(r["status"] == "Blocked" for r in create_results)
    assert all(r["evidence"]["request_sent"] is False for r in create_results)
    assert all("cost-sensitive" in (r["error"] or "") for r in create_results)
    assert all(r["metadata"].get("blocked_category") == "policy_excluded" for r in create_results)
