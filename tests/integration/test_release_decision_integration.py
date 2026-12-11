"""End-to-end proof that `qa run` really wires `decide_release` to the
resource-integrity gate: a real run against the fake Widget API, with the
widget resource's cleanup deliberately pointed at an id that can never be
deleted, must come out of `qa_run_full` with a real (not mocked)
`integrity_passed=False` and a release-decision.json/.md that says so.

Companion to the pure-function unit tests in tests/unit/test_release_decision.py
-- this test instead proves the orchestrator wiring in src/vqa/orchestrate.py
(around the `decide_release(...)` call) produces the right artifacts on disk
for a real, non-mocked failure.
"""

import json

import yaml

from vqa.orchestrate import qa_run_full


def _break_widget_cleanup(project_dir):
    """Point the widget resource's cleanup DELETE at an id that never
    exists, so every real cleanup attempt the engine makes during the run
    gets a real HTTP 404 back from the fake server -- a genuine,
    unmocked resource-integrity failure, not a simulated one."""
    path = project_dir / "resources.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["resources"]["widget"]["cleanup"]["path"]["widget_id"] = "does-not-exist"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")


def test_a_real_cleanup_failure_blocks_release_end_to_end(widget_project, live_server):
    _break_widget_cleanup(widget_project)

    result = qa_run_full(widget_project, environment="local")

    # The resource-integrity gate must have genuinely failed (not mocked):
    # the real DELETE attempts against the fake server came back 404.
    assert result.integrity is not None
    assert result.integrity.passed is False
    assert result.integrity.problems, "a real cleanup failure must be recorded"

    integrity_json = json.loads((result.run_dir / "resource-integrity.json").read_text(encoding="utf-8"))
    assert integrity_json["passed"] is False
    assert integrity_json["problems"]

    # The release decision the orchestrator wrote from that real failure.
    decision_json = json.loads(result.release_decision_path.read_text(encoding="utf-8"))
    assert decision_json["outcome"] == "defects_found"
    assert decision_json["headline"] == "RELEASE BLOCKED"
    assert any("cleaned up" in reason for reason in decision_json["reasons"])
    assert any("resource-integrity.json" in action for action in decision_json["next_actions"])

    decision_markdown = (result.run_dir / "release-decision.md").read_text(encoding="utf-8")
    assert "RELEASE BLOCKED" in decision_markdown
    assert "resource-integrity.json" in decision_markdown
