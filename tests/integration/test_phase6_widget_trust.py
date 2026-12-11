"""Phase 6 acceptance: trusted local Widget findings are not downgraded, and
every failure states where its expectation came from."""

import json

from vqa.orchestrate import qa_run
from vqa.plan import build_plan
from vqa.config import load_qa_project


def test_widget_run_keeps_trust_and_states_every_expectation_source(widget_project, live_server):
    exit_code, plan_path, results_path = qa_run(widget_project, environment="local")
    results = json.loads(results_path.read_text(encoding="utf-8"))["results"]
    plan = {t["test_id"]: t for t in json.loads(plan_path.read_text(encoding="utf-8"))["tests"]}

    for result in results:
        if result["status"] == "Fail":
            assert result["metadata"].get("expectation_source"), result["test_id"]
            assert result["metadata"].get("expectation_confidence"), result["test_id"]
            assert result["evidence"].get("failed_assertions"), result["test_id"]
        planned = plan[result["test_id"]]["metadata"]
        if result["status"] == "Fail" and planned.get("expectation_confidence") in ("declared", "authored"):
            # A trusted expectation that fails stays attributed to the API
            # (unless a contract or cleanup problem is the first cause).
            assert result["cause"] in ("API behavior", "contract mismatch", "cleanup", "environment"), result


def test_widget_baselines_are_all_verified_so_plan_carries_no_baseline_keys(widget_project, live_server):
    plan = build_plan(load_qa_project(widget_project), "local")
    assert not any("baseline_verified" in t.metadata for t in plan.tests)
    assert plan.tests
