"""Phase 6: run profiles, positive-baseline trust, all failed assertions."""

import json
from pathlib import Path

import pytest

from vqa.baseline import QAData
from vqa.config import ResourcesConfig, load_qa_project
from vqa.contract import load_contract
from vqa.execution.runner import run_test
from vqa.execution.transport import Response
from vqa.plan import PROFILES, build_plan
from vqa.results.classifier import classify
from vqa.validation.model import CheckResult

SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"


@pytest.fixture(autouse=True)
def _widget_api_key(monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")


# ---- run profiles ---------------------------------------------------------

def test_observe_is_default_and_leaves_plan_json_without_a_profile_header():
    project = load_qa_project(SAMPLE_PROJECT)
    default = build_plan(project, "local")
    assert PROFILES == ("observe", "strict")
    assert "profile" not in default.to_json_dict()
    assert build_plan(project, "local", profile="observe").to_json_dict() == default.to_json_dict()


def test_strict_blocks_inferred_and_unresolved_but_runs_declared_and_authored():
    project = load_qa_project(SAMPLE_PROJECT)
    observe = {t.test_id: t for t in build_plan(project, "local").tests}
    strict_plan = build_plan(project, "local", profile="strict")
    assert strict_plan.to_json_dict()["profile"] == "strict"

    saw_blocked = saw_ran = False
    for test in strict_plan.tests:
        confidence = test.metadata.get("expectation_confidence")
        before = observe[test.test_id]
        if confidence in ("inferred", "unresolved") and not before.blocked:
            saw_blocked = True
            assert test.blocked
            assert test.blocked_reason.startswith("strict profile:")
            assert f"rule {test.rule}" in test.blocked_reason
            assert test.metadata["expectation_source"] in test.blocked_reason
            assert test.metadata["profile_policy"] == test.blocked_reason
        elif confidence in ("declared", "authored"):
            assert test.blocked == before.blocked
            saw_ran = saw_ran or not test.blocked
    assert saw_blocked and saw_ran


def test_read_only_composes_with_strict():
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local", read_only=True, profile="strict")
    by_id = {t.test_id: t for t in plan.tests}
    assert by_id["createWidget.happy"].blocked
    assert "read-only" in by_id["createWidget.happy"].blocked_reason
    assert plan.profile == "strict"
    # a write keeps its read-only reason; strict never overwrites an existing block
    assert all("profile_policy" not in t.metadata for t in plan.tests if "read-only" in (t.blocked_reason or ""))


def test_unknown_profile_is_rejected():
    with pytest.raises(ValueError, match="unknown run profile"):
        build_plan(load_qa_project(SAMPLE_PROJECT), "local", profile="loose")


# ---- positive baseline trust ---------------------------------------------

def test_verified_baselines_add_no_metadata_keys():
    plan = build_plan(load_qa_project(SAMPLE_PROJECT), "local")
    assert not any("baseline_verified" in t.metadata for t in plan.tests)


def test_unverified_baseline_downgrades_negatives_and_strict_blocks_them(monkeypatch):
    from vqa.plan import assembler

    real = assembler.validate_positive_request
    monkeypatch.setattr(
        assembler, "validate_positive_request",
        lambda op, req: ["body.name: forced invalid"] if op.operation_id == "createWidget" else real(op, req),
    )
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local")
    negatives = [
        t for t in plan.tests
        if t.operation_id == "createWidget" and t.rule in ("G2", "G3", "G6", "G12", "G13") and not t.blocked
    ]
    assert negatives
    for test in negatives:
        assert test.metadata["baseline_verified"] is False
        assert "forced invalid" in test.metadata["baseline_unverified_reason"]
        assert test.metadata["expectation_confidence"] == "unresolved"
        assert test.metadata["expectation_trusted"] is False
    assert not any("baseline_verified" in t.metadata for t in plan.tests if t.operation_id != "createWidget")

    strict = build_plan(project, "local", profile="strict")
    negative_ids = {t.test_id for t in negatives}
    assert all(t.blocked for t in strict.tests if t.test_id in negative_ids)


# ---- all failed assertions ------------------------------------------------

def _contract(tmp_path):
    spec = {
        "openapi": "3.0.3", "info": {"title": "t", "version": "1"},
        "paths": {"/items": {"get": {"operationId": "listItems", "responses": {"200": {
            "description": "ok",
            "content": {"application/json": {"schema": {
                "type": "object", "required": ["id"],
                "properties": {"id": {"type": "integer"}, "token": {"type": "integer"}},
            }}},
        }}}}},
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return load_contract(path)


class _Transport:
    def __init__(self, status, body):
        self.status, self.body = status, body

    def send(self, method, path, **kwargs):
        return Response(self.status, {"content-type": "application/json"}, self.body, 1.0)


def _test(confidence, source):
    return {
        "test_id": "listItems.x", "operation_id": "listItems", "rule": "G3",
        "request": {"path": {}, "query": {}, "headers": {}, "cookies": {}, "body": None},
        "expected_status": 400, "blocked": False, "blocked_reason": None,
        "metadata": {"expectation_confidence": confidence, "expectation_source": source},
    }


def _run(contract, test, body, sensitive=()):
    return run_test(test, contract, ResourcesConfig(), QAData(), _Transport(200, body), "run", list(sensitive))


def test_status_and_schema_failures_are_both_recorded(tmp_path):
    contract = _contract(tmp_path)
    result = _run(contract, _test("inferred", "project validation_error_status=400"), {"id": "nope"})

    checks = [a["check"] for a in result.evidence["failed_assertions"]]
    assert checks == ["contract", "expectation"]
    assert result.error == result.evidence["failed_assertions"][0]["reason"]  # reason unchanged: first failure
    assert result.cause == "contract mismatch"
    assert result.metadata["expectation_source"] == "project validation_error_status=400"


def test_failed_assertions_are_scrubbed_and_absent_on_pass(tmp_path):
    contract = _contract(tmp_path)
    result = _run(contract, _test("inferred", "x"), {"id": 1, "token": "SEKRET123"}, sensitive=["token"])
    assert result.evidence["failed_assertions"]
    assert "SEKRET123" not in json.dumps(result.evidence)
    assert "SEKRET123" not in (result.error or "")

    ok = _test("declared", "x")
    ok["expected_status"] = 200
    passed = _run(contract, ok, {"id": 1})
    assert passed.status == "Pass" and "failed_assertions" not in passed.evidence


def test_authored_expectation_failure_stays_api_behavior_and_inferred_needs_review(tmp_path):
    contract = _contract(tmp_path)
    authored = _run(contract, _test("authored", "authored case"), {"id": 1})
    inferred = _run(contract, _test("inferred", "project default"), {"id": 1})
    assert authored.cause == "API behavior"
    assert inferred.cause == "needs review"


def test_unverified_baseline_negative_never_becomes_api_behavior(tmp_path):
    contract = _contract(tmp_path)
    test = _test("unresolved", "project default; downgraded because the positive baseline is unverified: x")
    assert _run(contract, test, {"id": 1}).cause == "needs review"


def test_classifier_failed_checks_keep_priority_order():
    def bad(reason):
        return CheckResult(False, reason=reason)

    verdict = classify(bad("c"), bad("e"), bad("l"), error_envelope_result=bad("env"))
    assert [name for name, _ in verdict.failed_checks] == ["contract", "error_envelope", "expectation", "latency"]
    assert verdict.reason == "c"
    assert classify().failed_checks == ()


# -- every runner lists ALL failed checks, not just the first ------------------


def _result(status, evidence):
    from vqa.results import TestResult

    return TestResult(
        test_id="t", operation_id="op", rule="G8", status=status, expected_status=200, actual_status=500,
        elapsed_ms=1.0, request={}, response=None, error="first reason", evidence=evidence,
    )


def test_finishing_a_result_lists_every_failed_check_in_priority_order():
    from vqa.execution.runner import _finish_result

    finished = _finish_result(_result("Fail", {
        "contract": {"passed": False, "reason": "Unknown response http status: 500"},
        "expectation": {"passed": False, "reason": "expected status 200, got 500"},
        "latency": {"passed": True, "reason": None},
        "cleanup": {"passed": False, "errors": ["cleanup deleteWidget returned HTTP 500"]},
    }), set())

    assert [item["check"] for item in finished.evidence["failed_assertions"]] == ["contract", "expectation", "cleanup"]
    assert finished.evidence["failed_assertions"][1]["reason"] == "expected status 200, got 500"
    assert finished.evidence["failed_assertions"][2]["reason"] == "cleanup deleteWidget returned HTTP 500"


def test_finishing_never_adds_assertions_to_a_pass_or_overwrites_a_runners_own_list():
    from vqa.execution.runner import _finish_result

    passed = _finish_result(_result("Pass", {"contract": {"passed": True, "reason": None}}), set())
    own = {"failed_assertions": [{"check": "expectation", "reason": "own"}],
           "contract": {"passed": False, "reason": "other"}}
    kept = _finish_result(_result("Fail", own), set())

    assert "failed_assertions" not in passed.evidence
    assert kept.evidence["failed_assertions"] == [{"check": "expectation", "reason": "own"}]


def test_failed_assertion_reasons_are_scrubbed_of_secrets():
    from vqa.execution.runner import _finish_result

    finished = _finish_result(_result("Fail", {
        "expectation": {"passed": False, "reason": "body echoed token s3cr3t-value-123"},
    }), {"s3cr3t-value-123"})

    assert "s3cr3t-value-123" not in json.dumps(finished.evidence)
