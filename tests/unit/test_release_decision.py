from __future__ import annotations

import json

from vqa.release_decision import decide_release, write_release_decision


def test_all_passing_evidence_is_ready_only_within_reviewed_scope(tmp_path):
    decision = decide_release([{"status": "Pass"}, {"status": "Pass"}])

    assert decision.outcome == "ready"
    assert decision.headline == "READY WITHIN REVIEWED SCOPE"
    assert "not a general production certification" in decision.summary
    json_path, markdown_path = write_release_decision(decision, tmp_path)
    assert json.loads(json_path.read_text(encoding="utf-8"))["outcome"] == "ready"
    assert "READY WITHIN REVIEWED SCOPE" in markdown_path.read_text(encoding="utf-8")


def test_failures_and_blocked_checks_have_distinct_actions():
    failed = decide_release([{"status": "Fail"}, {"status": "Pass"}])
    blocked = decide_release([{"status": "Blocked"}, {"status": "Pass"}])

    assert failed.outcome == "defects_found" and "reproduce" in failed.next_actions[0]
    assert blocked.outcome == "needs_setup" and "credentials" in blocked.next_actions[0]


def test_partial_and_engine_error_runs_cannot_be_used_as_release_evidence():
    assert decide_release([{"status": "Pass"}], partial_run=True).outcome == "cannot_assess"
    assert decide_release([{"status": "EngineError"}]).outcome == "cannot_assess"


def test_failed_integrity_check_blocks_release_even_when_all_checks_passed():
    decision = decide_release([{"status": "Pass"}, {"status": "Pass"}], integrity_passed=False)

    assert decision.outcome == "defects_found"
    assert decision.headline == "RELEASE BLOCKED"
    assert "cleanup" in decision.summary.lower() or "ownership" in decision.summary.lower()
    assert any("cleaned up" in reason for reason in decision.reasons)
    assert any("resource-integrity.json" in action for action in decision.next_actions)


def test_no_rows_at_all_cannot_be_assessed():
    decision = decide_release([])

    assert decision.outcome == "cannot_assess"
    assert decision.headline == "CANNOT ASSESS"
    assert decision.summary == "No checks produced evidence."
    assert decision.counts == {}
