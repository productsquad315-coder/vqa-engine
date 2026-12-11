"""The Coverage Gate. Direct answer to pilot feedback: the engine must
never silently produce a report with zero tests for a real endpoint (this
happened for POST /admin/tenants early on) -- it must fail loudly instead,
naming the operation."""

import pytest

from vqa.contract.model import ContractModel, Operation
from vqa.plan.coverage import CoverageGapError, check_spec_coverage, find_coverage_gaps
from vqa.plan.model import Plan
from vqa.rules.model import SkipRecord
from vqa.rules.model import TestDefinition as PlanTestDefinition


def _contract(*operation_ids: str) -> ContractModel:
    return ContractModel(
        spec_path="spec.json",
        operations=tuple(Operation(operation_id=op_id, method="GET", path=f"/{op_id}") for op_id in operation_ids),
    )


def _covered_test(operation_id: str) -> PlanTestDefinition:
    return PlanTestDefinition(
        test_id=f"{operation_id}.happy",
        operation_id=operation_id,
        rule="G1",
        request={},
        expected_status=200,
    )


def test_no_gaps_when_every_operation_has_at_least_one_test():
    contract = _contract("createWidget", "deleteWidget")
    plan = Plan(tests=[_covered_test("createWidget"), _covered_test("deleteWidget")])
    assert find_coverage_gaps(plan, contract) == []
    check_spec_coverage(plan, contract)  # does not raise


def test_gap_reported_for_an_operation_with_zero_tests():
    contract = _contract("createWidget", "onboardTenant")
    plan = Plan(tests=[_covered_test("createWidget")])
    gaps = find_coverage_gaps(plan, contract)
    assert len(gaps) == 1
    assert gaps[0].operation_id == "onboardTenant"


def test_gap_uses_the_skip_reason_when_one_was_recorded():
    contract = _contract("createWidget", "weirdOp")
    plan = Plan(
        tests=[_covered_test("createWidget")],
        skips=[SkipRecord(rule="G1", operation_id="weirdOp", field=None, reason="operation declares no 2xx response")],
    )
    gaps = find_coverage_gaps(plan, contract)
    assert gaps[0].reason == "operation declares no 2xx response"


def test_exceptions_list_opts_an_operation_out_of_the_gate():
    contract = _contract("createWidget", "deprecatedOp")
    plan = Plan(tests=[_covered_test("createWidget")])
    assert find_coverage_gaps(plan, contract, exceptions=["deprecatedOp"]) == []


def test_check_spec_coverage_raises_loudly_with_the_operation_named():
    contract = _contract("createWidget", "onboardTenant")
    plan = Plan(tests=[_covered_test("createWidget")])
    with pytest.raises(CoverageGapError) as exc_info:
        check_spec_coverage(plan, contract)
    assert "onboardTenant" in str(exc_info.value)
