import json

import pytest

from vqa.contract import ContractModel, Operation
from vqa.plan.coverage import build_operation_coverage, write_operation_coverage
from vqa.plan.model import Plan
from vqa.rules.model import TestDefinition as PlannedTest


def _test(test_id, operation_id, rule, *, blocked=False, metadata=None):
    return PlannedTest(
        test_id=test_id,
        operation_id=operation_id,
        rule=rule,
        request={},
        expected_status=200,
        blocked=blocked,
        blocked_reason="missing reviewed data" if blocked else None,
        metadata=metadata or {},
    )


def test_operation_coverage_separates_executable_blocked_and_categories(tmp_path):
    contract = ContractModel(spec_path="openapi.json", operations=(
        Operation(operation_id="createPet", method="POST", path="/pets", responses={"201": {}}),
        Operation(operation_id="getPet", method="GET", path="/pets/{id}", responses={"200": {}}),
    ))
    plan = Plan(tests=[
        _test("create.happy", "createPet", "G1"),
        _test("create.invalid", "createPet", "G6"),
        _test("create.auth", "createPet", "G13"),
        _test("create.lifecycle", "createPet", "G14"),
        _test("create.workflow", "createPet", "declared_case", metadata={"workflow_steps": [{"operation": "createPet"}]}),
        _test("get.blocked", "getPet", "G1", blocked=True),
    ])

    rows = build_operation_coverage(plan, contract)
    assert rows[0].to_json_dict() == {
        "operation_id": "createPet", "executable": 5, "blocked": 0,
        "auth": 1, "negative": 1, "journeys": 2, "excluded": False,
        "executable_rules": ["G1", "G13", "G14", "G6", "declared_case"], "blocked_rules": [],
        "status_counts": {}, "blocked_reason": "",
    }
    assert rows[1].executable == 0
    assert rows[1].blocked == 1
    assert rows[1].blocked_rules == ("G1",)
    # The blocked test's own blocked_reason ("missing reviewed data", set by
    # the _test() helper above) must be surfaced, not dropped -- this is
    # what lets coverage_confidence give a specific "blocked" message
    # instead of a generic fallback.
    assert rows[1].blocked_reason == "missing reviewed data"
    assert rows[1].to_json_dict()["blocked_reason"] == "missing reviewed data"

    path = tmp_path / "coverage.json"
    write_operation_coverage(rows, path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["operations"][1]["executable"] == 0
    assert saved["operations"][1]["blocked"] == 1


def test_coverage_exception_is_visible_in_the_matrix():
    contract = ContractModel(spec_path="openapi.json", operations=(
        Operation(operation_id="getPet", method="GET", path="/pets/{id}", responses={"200": {}}),
    ))
    row = build_operation_coverage(Plan(), contract, ["getPet"])[0]
    assert row.excluded is True
    assert row.executable == 0


def test_results_rows_are_grouped_into_per_operation_status_counts_and_reach_covered():
    """The real gap this closes: build_operation_coverage() previously had no
    way to receive execution evidence at all, so classify_operation()'s
    "covered" state was unreachable from any real pipeline caller. Feeding a
    real run's results.json rows in (grouped by operation_id/status) must
    make a passed operation classify as covered."""
    from vqa.coverage_confidence import classify_operation

    contract = ContractModel(spec_path="openapi.json", operations=(
        Operation(operation_id="createPet", method="POST", path="/pets", responses={"201": {}}),
        Operation(operation_id="getPet", method="GET", path="/pets/{id}", responses={"200": {}}),
    ))
    plan = Plan(tests=[_test("create.happy", "createPet", "G1")])
    results = [
        {"operation_id": "createPet", "status": "Pass", "test_id": "create.happy"},
        {"operation_id": "createPet", "status": "Pass", "test_id": "create.happy.2"},
        {"operation_id": "getPet", "status": "Blocked", "test_id": "get.blocked"},
        # Malformed/irrelevant rows must be tolerated, not raise.
        {"status": "Pass"},  # missing operation_id
        {"operation_id": "createPet"},  # missing status
        "not-even-a-mapping",
    ]

    rows = build_operation_coverage(plan, contract, results=results)
    by_id = {row.operation_id: row for row in rows}

    assert by_id["createPet"].status_counts == {"Pass": 2}
    assert by_id["getPet"].status_counts == {"Blocked": 1}

    create_classification = classify_operation(by_id["createPet"])
    assert create_classification.confidence == "covered"
    assert create_classification.completed == 2

    # "Blocked" status rows are not execution evidence -- still not covered.
    get_classification = classify_operation(by_id["getPet"])
    assert get_classification.confidence != "covered"


def test_omitting_results_keeps_status_counts_empty_and_covered_unreachable():
    """Plan-time/onboarding callers that have no execution evidence yet must
    see unchanged behavior: no fabricated 'covered' state."""
    from vqa.coverage_confidence import classify_operation

    contract = ContractModel(spec_path="openapi.json", operations=(
        Operation(operation_id="createPet", method="POST", path="/pets", responses={"201": {}}),
    ))
    plan = Plan(tests=[_test("create.happy", "createPet", "G1")])

    row = build_operation_coverage(plan, contract)[0]
    assert row.status_counts == {}
    assert classify_operation(row).confidence == "safely_testable"


def test_failed_coverage_write_keeps_the_previous_file(tmp_path, monkeypatch):
    import errno

    from vqa import atomic_io
    from vqa.atomic_io import AtomicWriteError
    from vqa.plan.coverage import OperationCoverage

    row = OperationCoverage("op", 1, 0, 0, 0, 0, False, ("G1",), ())
    path = tmp_path / "coverage.json"
    write_operation_coverage([row], path)
    before = path.read_bytes()
    assert before.endswith(b"\n") and b"\r" not in before

    def disk_full(src, dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(atomic_io, "_replace_with_retry", disk_full)
    other = OperationCoverage("other", 9, 0, 0, 0, 0, False, ("G1",), ())
    with pytest.raises(AtomicWriteError):
        write_operation_coverage([other], path)
    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["coverage.json"]  # no temp litter
