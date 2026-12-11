"""Plan.counts() must name every opt-in rule's own category, not just the
default-generated ones. A live run against GitHub/NASA (G15 pagination, G17
rate_limit) surfaced that `qa plan`'s printed "N tests planned: ..." summary
silently dropped G14/G15/G16/G17/G18/G19/G20/G21 from its breakdown -- the
total (len(plan.tests)) counted them, but no category in the printed line
ever did, so the numbers didn't add up and an opt-in check's presence in the
plan was invisible in the CLI's own summary.
"""

from vqa.plan.model import Plan
from vqa.rules.model import TestDefinition


def _test(rule: str, test_id: str = "op.case") -> TestDefinition:
    return TestDefinition(test_id=test_id, operation_id="op", rule=rule, request={}, expected_status=None)


def test_counts_names_every_opt_in_rule_category():
    plan = Plan(tests=[
        _test("G14", "op.lifecycle"),
        _test("G15", "op.pagination"),
        _test("G16", "op.async_job"),
        _test("G17", "op.rate_limit"),
        _test("G18", "op.collection_invariants"),
        _test("G19", "op.transition"),
        _test("G20", "op.method_enforcement"),
        _test("G21", "op.openapi_link"),
    ])
    counts = plan.counts()
    assert counts == {
        "lifecycle": 1,
        "pagination": 1,
        "async_job": 1,
        "rate_limit": 1,
        "collection_invariant": 1,
        "transition": 1,
        "method_enforcement": 1,
        "openapi_link": 1,
    }
    # len(plan.tests) must always equal the sum of what the breakdown names --
    # that mismatch (8 tests total, 0 accounted for) is exactly the bug.
    assert sum(counts.values()) == len(plan.tests)


def test_counts_breakdown_sum_matches_total_for_mixed_plan():
    plan = Plan(tests=[_test("G1"), _test("G15", "op.pagination"), _test("G17", "op.rate_limit")])
    counts = plan.counts()
    assert sum(counts.values()) == len(plan.tests) == 3
    assert counts["pagination"] == 1
    assert counts["rate_limit"] == 1
