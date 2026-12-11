"""Plan lockfile: diffing a freshly-built Plan against a locked baseline.
Direct answer to a V1 non-goal ("spec churn causes confusion about which
tests changed") without depending on oasdiff -- diffs the compiled plan
itself, which changes whenever the spec, qa.yaml, resources.yaml, or a
declared case changes, whichever layer actually moved."""

from vqa.plan.lockfile import diff_plan, diff_plan_dicts
from vqa.plan.model import Plan
from vqa.rules.model import TestDefinition as PlanTestDefinition


def _test(test_id, expected_status=200, **overrides):
    base = dict(
        test_id=test_id,
        operation_id="op1",
        rule="G1",
        request={"path": {}, "query": {}, "headers": {}, "body": None},
        expected_status=expected_status,
    )
    base.update(overrides)
    return PlanTestDefinition(**base)


def test_no_lockfile_means_no_diff_at_all():
    plan = Plan(tests=[_test("op1.happy")])
    assert diff_plan(plan, None) is None


def test_identical_plan_has_no_drift():
    plan = Plan(tests=[_test("op1.happy")])
    locked = plan.to_json_dict()
    diff = diff_plan(plan, locked)
    assert not diff.has_drift
    assert diff.unchanged_count == 1
    assert diff.added == () and diff.removed == () and diff.changed == ()


def test_a_new_test_id_shows_as_added():
    locked = Plan(tests=[_test("op1.happy")]).to_json_dict()
    plan = Plan(tests=[_test("op1.happy"), _test("op2.happy")])
    diff = diff_plan(plan, locked)
    assert diff.added == ("op2.happy",)
    assert diff.removed == () and diff.changed == ()


def test_a_removed_test_id_shows_as_removed():
    locked = Plan(tests=[_test("op1.happy"), _test("op2.happy")]).to_json_dict()
    plan = Plan(tests=[_test("op1.happy")])
    diff = diff_plan(plan, locked)
    assert diff.removed == ("op2.happy",)


def test_a_test_with_the_same_id_but_different_content_shows_as_changed():
    locked = Plan(tests=[_test("op1.happy", expected_status=200)]).to_json_dict()
    plan = Plan(tests=[_test("op1.happy", expected_status=201)])  # e.g. spec's declared status changed
    diff = diff_plan(plan, locked)
    assert diff.changed == ("op1.happy",)
    assert diff.added == () and diff.removed == ()


def test_summary_line_reports_all_three_kinds_of_drift():
    locked = Plan(tests=[_test("stays_same"), _test("gets_removed"), _test("gets_changed", expected_status=200)]).to_json_dict()
    plan = Plan(
        tests=[_test("stays_same"), _test("gets_changed", expected_status=201), _test("brand_new")]
    )
    diff = diff_plan(plan, locked)
    line = diff.summary_line()
    assert "1 added" in line and "1 removed" in line and "1 changed" in line
    assert "1 unchanged" in line


def test_diff_plan_dicts_is_equivalent_for_a_plain_dict_of_tests():
    locked = Plan(tests=[_test("op1.happy")]).to_json_dict()
    current = {"op1.happy": _test("op1.happy").to_json_dict(), "op2.happy": _test("op2.happy").to_json_dict()}
    diff = diff_plan_dicts(current, locked)
    assert diff.added == ("op2.happy",)


def test_lockfile_never_stores_a_resolved_secret_and_does_not_report_phantom_drift(tmp_path):
    from vqa.plan.lockfile import load_lock, write_lock

    secrets = {"s3cr3t-value": "${secret:API_TOKEN}"}
    resolved = Plan(tests=[_test("op1.happy", request={"headers": {"Authorization": "Bearer s3cr3t-value"}})])
    unresolved = Plan(tests=[_test("op1.happy", request={"headers": {"Authorization": "Bearer ${secret:API_TOKEN}"}})])

    lock = tmp_path / "plan.lock.json"
    write_lock(resolved, lock, secrets)

    assert "s3cr3t-value" not in lock.read_text(encoding="utf-8")
    assert "${secret:API_TOKEN}" in lock.read_text(encoding="utf-8")
    # `qa run` (secret resolved) and `qa plan` (secret absent) both match it.
    assert not diff_plan(resolved, load_lock(lock), secrets).has_drift
    assert not diff_plan(unresolved, load_lock(lock), secrets).has_drift
