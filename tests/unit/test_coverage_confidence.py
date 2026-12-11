from __future__ import annotations

import pytest

from vqa.coverage_confidence import classify_operation, summarize_coverage


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"operation_id": "read", "completed": 2}, "covered"),
        ({"operation_id": "write", "executable": 1}, "safely_testable"),
        ({"operation_id": "login", "blocked": 1, "blocked_reason": "missing test secret"}, "blocked"),
        ({"operation_id": "opaque"}, "unknown"),
        ({"operation_id": "legacy", "excluded": True, "excluded_reason": "retired endpoint"}, "excluded_with_reason"),
    ],
)
def test_classifies_exactly_the_five_customer_facing_confidence_states(row, expected):
    result = classify_operation(row)

    assert result.confidence == expected
    assert result.reason
    assert result.action


def test_completed_evidence_and_explicit_exclusions_have_intentional_precedence():
    completed = classify_operation({"operation_id": "mixed", "completed": 1, "blocked": 2})
    excluded = classify_operation({"operation_id": "excluded", "excluded": True, "completed": 3})

    assert completed.confidence == "covered"
    assert excluded.confidence == "excluded_with_reason"


def test_existing_operation_coverage_shape_is_accepted_and_reports_runnable_with_blocked_context():
    summary = summarize_coverage([
        {
            "operation_id": "createPet", "executable": 2, "blocked": 1,
            "excluded": False, "executable_rules": ["G1"], "blocked_rules": ["G14"],
        },
        {"operation_id": "deletePet", "executable": 0, "blocked": 1, "excluded": False},
    ])

    create, delete = summary.operations
    assert create.confidence == "safely_testable"
    assert "1 additional check(s) remain blocked" in create.reason
    assert delete.confidence == "blocked"


def test_summary_is_serializable_complete_and_stably_sorted():
    summary = summarize_coverage([
        {"operation_id": "zeta", "excluded_reason": "owned by another team"},
        {"operation_id": "alpha", "status_counts": {"Pass": 1, "Blocked": 9}},
        {"operation_id": "middle"},
    ])

    payload = summary.to_dict()
    assert [item["operation_id"] for item in payload["operations"]] == ["alpha", "middle", "zeta"]
    assert payload["total_operations"] == 3
    assert payload["counts"] == {
        "covered": 1,
        "safely_testable": 0,
        "blocked": 0,
        "unknown": 1,
        "excluded_with_reason": 1,
    }


def test_rejects_ambiguous_operation_identity_and_duplicate_rows():
    with pytest.raises(ValueError, match="operation_id"):
        classify_operation({"executable": 1})
    with pytest.raises(ValueError, match="duplicate"):
        summarize_coverage([{"operation_id": "same"}, {"operation_id": "same"}])


def test_real_pipeline_shaped_coverage_rows_reach_covered_and_blocked_with_detail():
    """Guards against the gap found in review: the only real production
    caller (cli.py's coverage-confidence command) builds its rows from
    plan.coverage.build_operation_coverage(), whose to_json_dict() must
    emit the exact keys classify_operation() reads here -- "status_counts"
    for completed evidence and "blocked_reason" for blocked detail -- not
    just the hand-crafted "completed"/"blocked_reason" keys used in the
    tests above."""
    from vqa.contract import ContractModel, Operation
    from vqa.plan.coverage import build_operation_coverage
    from vqa.plan.model import Plan
    from vqa.rules.model import TestDefinition

    contract = ContractModel(spec_path="openapi.json", operations=(
        Operation(operation_id="createPet", method="POST", path="/pets", responses={"201": {}}),
        Operation(operation_id="deletePet", method="DELETE", path="/pets/{id}", responses={"204": {}}),
    ))
    plan = Plan(tests=[
        TestDefinition(test_id="create.happy", operation_id="createPet", rule="G1", request={}, expected_status=201),
        TestDefinition(
            test_id="delete.blocked", operation_id="deletePet", rule="G1", request={}, expected_status=204,
            blocked=True, blocked_reason="missing a reviewed sample petId",
        ),
    ])
    results = [{"operation_id": "createPet", "status": "Pass", "test_id": "create.happy"}]

    rows = build_operation_coverage(plan, contract, results=results)
    summary = summarize_coverage(rows)
    by_id = {op.operation_id: op for op in summary.operations}

    assert by_id["createPet"].confidence == "covered"
    assert by_id["deletePet"].confidence == "blocked"
    assert "missing a reviewed sample petId" in by_id["deletePet"].reason
