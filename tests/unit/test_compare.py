"""Comparison must not turn drift or broken evidence into a regression claim."""

import hashlib
import json

import pytest

from vqa.compare import CompareError, compare_runs


def _bundle(root, name, statuses, *, environment="staging", spec=None, target=None, engine="0.1.0", plan_marker="same"):
    directory = root / name
    directory.mkdir()
    plan = {"tests": [{"test_id": test_id, "rule": plan_marker} for test_id in statuses]}
    results = {"results": [{"test_id": test_id, "status": status} for test_id, status in statuses.items()]}
    artifacts = {}
    for filename, payload in (("plan.json", plan), ("results.json", results)):
        data = (json.dumps(payload, sort_keys=True) + "\n").encode()
        (directory / filename).write_bytes(data)
        artifacts[filename] = {
            "path": filename, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
        }
    manifest = {"schema_version": 1, "environment": environment, "artifacts": artifacts}
    if spec is not None:
        manifest["spec_sha256"] = spec
    if target is not None:
        manifest["target_fingerprint"] = target
    if engine is not None:
        manifest["vqa_version"] = engine
    (directory / "run-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


def test_stable_ids_classify_changes_without_guessing_missing_coverage(tmp_path):
    older = _bundle(tmp_path, "older", {
        "new": "Pass", "fixed": "Fail", "persistent": "Fail", "blocked": "Pass",
        "gone": "Pass", "steady": "Pass",
    }, spec="abc", target="same")
    newer = _bundle(tmp_path, "newer", {
        "new": "Fail", "fixed": "Pass", "persistent": "Fail", "blocked": "Blocked",
        "added": "Pass", "steady": "Pass",
    }, spec="abc", target="same")

    comparison = compare_runs(older, newer)
    categories = {item.test_id: item.category for item in comparison.transitions}
    assert categories == {
        "new": "new_failure", "fixed": "fixed", "persistent": "persistent_failure",
        "blocked": "newly_blocked", "gone": "removed", "added": "new_coverage",
        "steady": "stable_pass",
    }
    assert comparison.drift == {"environment": "same", "target": "same", "spec": "same", "engine": "same", "plan": "changed"}
    assert not comparison.regression_confidence


def test_identical_inputs_allow_regression_confidence(tmp_path):
    older = _bundle(tmp_path, "older", {"test": "Pass"}, spec="abc", target="target")
    newer = _bundle(tmp_path, "newer", {"test": "Fail"}, spec="abc", target="target")
    comparison = compare_runs(older, newer)
    assert comparison.regression_confidence
    assert comparison.transitions[0].category == "new_failure"


def test_unknown_drift_is_visible(tmp_path):
    older = _bundle(tmp_path, "older", {"test": "Pass"})
    newer = _bundle(tmp_path, "newer", {"test": "Fail"}, environment="production")
    comparison = compare_runs(older, newer)
    assert comparison.drift == {
        "environment": "changed", "target": "unknown", "spec": "unknown", "engine": "same", "plan": "same",
    }
    assert not comparison.regression_confidence


def test_new_plan_id_without_result_is_blocked_not_covered(tmp_path):
    older = _bundle(tmp_path, "older", {"existing": "Pass"})
    newer = _bundle(tmp_path, "newer", {"existing": "Pass", "unfinished": "Blocked"})
    payload = {"results": [{"test_id": "existing", "status": "Pass"}]}
    data = (json.dumps(payload) + "\n").encode()
    (newer / "results.json").write_bytes(data)
    manifest = json.loads((newer / "run-manifest.json").read_text(encoding="utf-8"))
    manifest["artifacts"]["results.json"].update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
    (newer / "run-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    comparison = compare_runs(older, newer)
    unfinished = next(item for item in comparison.transitions if item.test_id == "unfinished")
    assert (unfinished.newer, unfinished.category) == ("Not Executed", "newly_blocked")


def test_tampered_bundle_is_rejected_before_comparison(tmp_path):
    older = _bundle(tmp_path, "older", {"test": "Pass"})
    newer = _bundle(tmp_path, "newer", {"test": "Fail"})
    (newer / "results.json").write_text('{"results": []}', encoding="utf-8")
    with pytest.raises(CompareError, match="evidence digest differs"):
        compare_runs(older, newer)


def test_undeclared_artifact_and_duplicate_result_id_are_rejected(tmp_path):
    older = _bundle(tmp_path, "older", {"test": "Pass"})
    newer = _bundle(tmp_path, "newer", {"test": "Fail"})
    (newer / "extra.txt").write_text("unexpected", encoding="utf-8")
    with pytest.raises(CompareError, match="inventory differs"):
        compare_runs(older, newer)
    (newer / "extra.txt").unlink()
    results = json.loads((newer / "results.json").read_text(encoding="utf-8"))
    results["results"].append(results["results"][0])
    data = json.dumps(results).encode()
    (newer / "results.json").write_bytes(data)
    manifest = json.loads((newer / "run-manifest.json").read_text(encoding="utf-8"))
    manifest["artifacts"]["results.json"].update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
    (newer / "run-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(CompareError, match="duplicate result test ID"):
        compare_runs(older, newer)


def test_cli_reports_drift_and_refuses_tampering(tmp_path, capsys):
    from vqa.cli import main

    older = _bundle(tmp_path, "older", {"test": "Pass"})
    newer = _bundle(tmp_path, "newer", {"test": "Fail"})
    assert main(["compare", str(older), str(newer)]) == 0
    output = capsys.readouterr().out
    assert "spec=unknown" in output
    assert "test: Pass -> Fail (new_failure)" in output
    assert "Regression confidence: unverified" in output
    (newer / "results.json").write_text("{}", encoding="utf-8")
    assert main(["compare", str(older), str(newer)]) == 1
    assert "BLOCKED:" in capsys.readouterr().out




def test_a_newly_added_test_that_fails_is_not_hidden_as_plain_new_coverage(tmp_path):
    older = _bundle(tmp_path, "older", {"steady": "Pass"}, spec="abc", target="same")
    newer = _bundle(tmp_path, "newer", {"steady": "Pass", "added_ok": "Pass", "added_bad": "Fail"}, spec="abc", target="same")

    categories = {item.test_id: item.category for item in compare_runs(older, newer).transitions}

    assert categories["added_ok"] == "new_coverage"
    assert categories["added_bad"] == "new_failing_coverage"
