"""Part 4 of the pilot feedback: the report's Dashboard, Bug Tracking and
Commitments Coverage sheets must be auto-populated from results.json with
LITERAL values -- no manual reconciliation, no unresolved formulas -- but
only on the engine's own default template; a project's own custom template
stays exactly as supplied (see test_build_report_from_template_preserves_
untouched_sheets in test_reporting_excel.py, which this must not break)."""

from vqa.reporting.excel import build_bug_rows, build_commitments_rows, build_report


def _result(test_id, status, actual_status=200, error=None, operation_id="op1", module="widgets"):
    return {
        "test_id": test_id,
        "operation_id": operation_id,
        "rule": "G1",
        "status": status,
        "expected_status": 200,
        "actual_status": actual_status,
        "elapsed_ms": 10.0,
        "request": {"path": {}, "query": {}, "headers": {}, "body": None},
        "response": {"status": actual_status, "headers": {}, "body": {}} if status != "Blocked" else None,
        "error": error,
        "metadata": {"module": module, "endpoint": "GET /x"},
    }


def test_bug_rows_only_include_application_defect_fails():
    results = [
        _result("t1", "Pass"),
        _result("t2", "Fail", actual_status=401),  # auth/credential -- no bug row
        _result("t3", "Fail", actual_status=422),  # application defect -- gets a bug row
        _result("t4", "Blocked", error="fixture failed"),
    ]
    rows, bug_id_by_test_id = build_bug_rows(results)
    assert len(rows) == 1
    assert rows[0]["Test Case ID"] == "t3"
    assert rows[0]["Status"] == "Open"
    assert bug_id_by_test_id == {"t3": rows[0]["Bug ID"]}


def test_bug_ids_are_sequential_and_stable():
    results = [_result(f"t{i}", "Fail", actual_status=422) for i in range(3)]
    rows, _ = build_bug_rows(results)
    assert [r["Bug ID"] for r in rows] == ["BUG-001", "BUG-002", "BUG-003"]


def test_bug_rows_carry_the_same_confidence_the_findings_sheet_uses():
    """A bug grouped from a result the classifier is confident about must
    read "confirmed" in Bug Tracking, and one it could not fully attribute
    to the application must read "needs review" -- the same hedge the
    Findings sheet and Dashboard already carry for these results. Losing
    that distinction on this sheet was the gap this test guards against."""
    confirmed_result = _result("t1", "Fail", actual_status=422)
    confirmed_result["evidence"] = {"cleanup": {"passed": False}}

    needs_review_result = _result("t2", "Fail", actual_status=500, operation_id="op2")
    needs_review_result["cause"] = "needs review"

    rows, _ = build_bug_rows([confirmed_result, needs_review_result])

    by_test_id = {row["Test Case ID"]: row for row in rows}
    assert by_test_id["t1"]["Confidence"] == "confirmed"
    assert by_test_id["t2"]["Confidence"] == "needs review"
    # The two rows must be visibly distinguishable on this one column.
    assert by_test_id["t1"]["Confidence"] != by_test_id["t2"]["Confidence"]


def test_commitment_verdict_is_pass_when_every_linked_test_passed():
    results = [_result("t1", "Pass"), _result("t2", "Pass")]
    commitments = [{"id": "C1", "text": "widgets can be listed", "test_ids": ["t1", "t2"]}]
    rows = build_commitments_rows(commitments, results, {})
    assert rows[0]["Verdict"] == "Pass"


def test_commitment_verdict_is_fail_if_any_linked_test_failed():
    results = [_result("t1", "Pass"), _result("t2", "Fail", actual_status=422)]
    commitments = [{"id": "C1", "text": "widgets can be listed", "test_ids": ["t1", "t2"]}]
    _, bug_id_by_test_id = build_bug_rows(results)
    rows = build_commitments_rows(commitments, results, bug_id_by_test_id)
    assert rows[0]["Verdict"] == "Fail"
    assert rows[0]["Bug IDs"] == bug_id_by_test_id["t2"]


def test_commitment_with_no_matching_test_ids_is_not_tested():
    commitments = [{"id": "C1", "text": "something untested", "test_ids": ["ghost"]}]
    rows = build_commitments_rows(commitments, [], {})
    assert rows[0]["Verdict"] == "Not tested"


def test_build_report_populates_dashboard_bug_tracking_and_commitments_on_default_template():
    results = [
        _result("t1", "Pass"),
        _result("t2", "Fail", actual_status=422),
    ]
    commitments = [{"id": "C1", "text": "widgets can be listed", "test_ids": ["t1"]}]
    wb = build_report(results, commitments=commitments)

    dashboard_text = "\n".join(str(c.value) for row in wb["Dashboard"].iter_rows() for c in row if c.value)
    assert "Total test cases" in dashboard_text
    assert "application defect" in dashboard_text

    bug_ws = wb["Bug Tracking"]
    assert bug_ws.cell(row=2, column=1).value == "BUG-001"

    commitments_ws = wb["Commitments Coverage"]
    assert commitments_ws.cell(row=2, column=1).value == "C1"
    assert commitments_ws.cell(row=2, column=3).value == "Pass"


def test_build_report_with_no_commitments_declared_says_so():
    results = [_result("t1", "Pass")]
    wb = build_report(results)
    commitments_ws = wb["Commitments Coverage"]
    assert "No commitments declared" in commitments_ws.cell(row=2, column=1).value
