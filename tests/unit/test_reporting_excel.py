from vqa.reporting.excel import (
    TEST_CASES_COLUMNS,
    _estimate_row_height,
    build_default_template,
    build_report,
    format_actual_result,
    format_test_data,
    plan_rows,
    result_to_row,
)


def _result(test_id, rule, status, operation_id="op1", **overrides):
    base = {
        "test_id": test_id,
        "operation_id": operation_id,
        "rule": rule,
        "status": status,
        "expected_status": 200,
        "actual_status": 200 if status == "Pass" else 422,
        "elapsed_ms": 10.0,
        "request": {"path": {}, "query": {}, "headers": {}, "body": None},
        "response": {"status": 200 if status == "Pass" else 422, "headers": {}, "body": {"k": "v"}},
        "error": None if status == "Pass" else "boom",
        "metadata": {"module": "widgets", "endpoint": "GET /x", "field": f"body.{test_id}"},
    }
    base.update(overrides)
    return base


def test_default_template_has_expected_sheets_and_columns():
    wb = build_default_template()
    assert set(wb.sheetnames) >= {"Dashboard", "Test Cases", "Generated Checks", "Bug Tracking"}
    header = [c.value for c in wb["Test Cases"][1]]
    assert header == [
        "Test Case ID", "Module", "Test Scenario", "Test Case Description", "Test Data",
        "Expected Result", "Actual Result", "Status", "Endpoint (Method + Path)", "Basis",
        "Finding ID",
    ]


def test_sarif_finding_row_keeps_rule_location_fingerprint_and_help():
    finding = _result(
        "external.semgrep.sarif.rule.fp",
        "EXT",
        "Fail",
        expected_status=None,
        actual_status=None,
        response=None,
        error="unsafe call",
        metadata={
            "external_format": "sarif",
            "tool": "semgrep",
            "scanner": "Semgrep",
            "case_name": "Unsafe call",
            "rule_id": "python.unsafe-call",
            "severity": "warning",
            "location": {"uri": "src/app.py", "start_line": 12},
            "fingerprint": "abc123",
            "help_uri": "https://example.test/rule",
            "module": "Security / semgrep",
            "source": "SARIF: Semgrep",
        },
    )

    row = result_to_row(finding)

    assert "Semgrep: Unsafe call [warning]" == row["Test Scenario"]
    assert "Rule: python.unsafe-call" in row["Test Case Description"]
    assert "src/app.py:12" in row["Test Case Description"]
    assert "abc123" in row["Test Case Description"]
    assert "https://example.test/rule" in row["Test Case Description"]


def test_k6_threshold_row_keeps_metric_values_and_duration():
    finding = _result(
        "external.load.k6.http_req_duration.threshold",
        "EXT",
        "Fail",
        expected_status=None,
        actual_status=None,
        response=None,
        error="k6 threshold failed",
        metadata={
            "external_format": "k6",
            "tool": "load-smoke",
            "case_name": "http_req_duration: p(95)<300",
            "metric": "http_req_duration",
            "metric_type": "trend",
            "contains": "time",
            "threshold": "p(95)<300",
            "values": {"avg": 120.4, "p(95)": 310.2},
            "duration_ms": 10000,
            "module": "Performance / load-smoke",
            "source": "k6 summary: load-smoke",
        },
    )

    row = result_to_row(finding)

    assert row["Test Scenario"] == "load-smoke: http_req_duration: p(95)<300"
    assert "Metric: http_req_duration (trend/time)" in row["Test Case Description"]
    assert '"p(95)": 310.2' in row["Test Case Description"]
    assert "Duration: 10000 ms" in row["Test Case Description"]
    assert row["Expected Result"] == "k6 threshold passes: p(95)<300"


def test_playwright_json_row_keeps_project_retry_location_and_artifact():
    finding = _result(
        "external.e2e.playwright.chrome.checkout",
        "EXT",
        "Pass",
        expected_status=None,
        actual_status=None,
        response=None,
        error="passed after 1 failed attempt(s)",
        metadata={
            "external_format": "playwright",
            "tool": "existing-e2e",
            "project": "Desktop Chrome",
            "case_name": "submits an order",
            "location": {"file": "tests/checkout.spec.ts", "line": 12},
            "attempt_count": 2,
            "playwright_status": "passed",
            "flaky": True,
            "attachments": [{"name": "trace", "path": "integrations/e2e/trace.zip"}],
            "trace": "integrations/e2e/trace.zip",
            "module": "Browser / existing-e2e",
            "source": "Playwright Test JSON",
        },
    )

    row = result_to_row(finding)

    assert row["Test Scenario"] == "existing-e2e [Desktop Chrome]: submits an order [flaky]"
    assert "tests/checkout.spec.ts:12" in row["Test Case Description"]
    assert "Attempts: 2" in row["Test Case Description"]
    assert "Attachments retained: 1" in row["Test Case Description"]
    assert row["Expected Result"] == "Playwright browser test reaches its configured expected status"
    assert "Trace: integrations/e2e/trace.zip" in row["Actual Result"]


def test_report_has_non_blocking_coverage_guidance_sheet():
    guidance = [{
        "operation_id": "startExport",
        "category": "async_job",
        "reason": "declares HTTP 202",
        "suggested_config": "async_jobs:\n  - start_operation: startExport",
    }]
    wb = build_report([], coverage_guidance=guidance)
    ws = wb["Coverage Guidance"]
    assert [cell.value for cell in ws[1]] == [
        "Operation", "Missing Category", "Why Suggested", "Configuration Starting Point"
    ]
    assert ws["A2"].value == "startExport"
    assert ws["B2"].value == "async_job"


def test_g1_and_declared_case_rows_are_never_summarized_regardless_of_count():
    results = [_result(f"op{i}.happy", "G1", "Pass", operation_id=f"op{i}") for i in range(20)]
    test_cases, generated = plan_rows(results, summary_threshold=10)
    assert len(test_cases) == 20
    assert generated == []


def test_small_group_under_threshold_is_never_summarized():
    results = [_result(f"op1.required.f{i}", "G3", "Pass") for i in range(5)]
    test_cases, generated = plan_rows(results, summary_threshold=10)
    assert len(test_cases) == 5
    assert generated == []


def test_large_all_passing_group_is_summarized_with_detail_moved_out():
    results = [_result(f"op1.required.f{i}", "G3", "Pass") for i in range(12)]
    test_cases, generated = plan_rows(results, summary_threshold=10)
    assert len(test_cases) == 1
    assert test_cases[0]["Status"] == "Pass"
    assert "12 checks" in test_cases[0]["Test Scenario"]
    assert "12 passed" in test_cases[0]["Test Scenario"]
    assert len(generated) == 12


def test_one_failure_in_an_otherwise_summarizable_group_prevents_summarizing():
    results = [_result(f"op1.required.f{i}", "G3", "Pass") for i in range(11)]
    results.append(_result("op1.required.f11", "G3", "Fail"))
    test_cases, generated = plan_rows(results, summary_threshold=10)
    assert len(test_cases) == 12  # every row written individually
    assert generated == []
    assert sum(1 for r in test_cases if r["Status"] == "Fail") == 1


def test_one_blocked_in_an_otherwise_summarizable_group_prevents_summarizing():
    results = [_result(f"op1.required.f{i}", "G3", "Pass") for i in range(11)]
    results.append(_result("op1.required.f11", "G3", "Blocked"))
    test_cases, generated = plan_rows(results, summary_threshold=10)
    assert len(test_cases) == 12


def test_g2_and_g3_groups_for_the_same_operation_are_never_mixed():
    results = [_result(f"op1.boundary.f{i}", "G2", "Pass") for i in range(12)]
    results += [_result(f"op1.required.f{i}", "G3", "Pass") for i in range(12)]
    test_cases, generated = plan_rows(results, summary_threshold=10)
    assert len(test_cases) == 2  # one summary row per rule-group
    assert len(generated) == 24


def test_actual_result_format_is_readable_multiline():
    result = _result("x", "G1", "Pass")
    text = format_actual_result(result)
    assert text.startswith("HTTP 200  (10.0ms)\n")
    assert '"k": "v"' in text  # pretty-printed, not compact


def test_actual_result_uses_keys_only_summary_for_large_bodies():
    big_body = {f"field_{i}": "x" * 20 for i in range(30)}
    result = _result("x", "G1", "Pass", response={"status": 200, "headers": {}, "body": big_body})
    text = format_actual_result(result)
    assert "__keys__" in text


def test_blocked_row_actual_result_shows_the_reason():
    result = _result("x", "G1", "Blocked", response=None, error="path.widget_id needs a bound fixture")
    text = format_actual_result(result)
    assert "needs a bound fixture" in text


def test_default_template_sets_real_column_widths_not_just_dashboard():
    wb = build_default_template()
    tc = wb["Test Cases"]
    for name, width in TEST_CASES_COLUMNS:
        col_letter = tc.cell(row=1, column=[n for n, _ in TEST_CASES_COLUMNS].index(name) + 1).column_letter
        assert tc.column_dimensions[col_letter].width == width


def test_test_scenario_and_description_are_not_identical_text():
    result = _result("createWidget.boundary.body.quantity.at_min", "G2", "Pass")
    result["metadata"] = {"module": "widgets", "endpoint": "POST /x", "field": "body.quantity", "edge": "at_min"}
    row = result_to_row(result)
    assert row["Test Scenario"] != row["Test Case Description"]
    assert "quantity" in row["Test Scenario"]
    assert "G2" in row["Test Case Description"]


def test_g6_invalid_value_scenario_and_description_are_readable():
    result = _result("createWidget.invalid.body.asset_type.invalid_enum", "G6", "Pass", expected_status=422)
    result["metadata"] = {"module": "widgets", "endpoint": "POST /x", "field": "body.asset_type", "variant": "invalid_enum"}
    row = result_to_row(result)
    assert "asset_type" in row["Test Scenario"]
    assert "is rejected" in row["Test Scenario"]
    assert "G6" in row["Test Case Description"]
    assert "invalid_enum" in row["Test Case Description"]


def test_g6_omitted_variant_scenario_says_still_succeeds():
    result = _result("createWidget.invalid.body.tags.omitted", "G6", "Pass", expected_status=201)
    result["metadata"] = {"module": "widgets", "endpoint": "POST /x", "field": "body.tags", "variant": "omitted"}
    row = result_to_row(result)
    assert "still succeeds" in row["Test Scenario"]


def test_g7_cross_tenant_scenario_and_description_are_readable():
    result = _result("widget.cross_tenant_isolation", "G7", "Pass", expected_status=None)
    result["metadata"] = {"module": "widgets", "endpoint": "GET /x", "resource_name": "widget"}
    row = result_to_row(result)
    assert "cross-tenant" in row["Test Scenario"].lower()
    assert "widget" in row["Test Scenario"]
    assert "G7" in row["Test Case Description"]


def test_test_data_strips_empty_containers():
    result = _result("x", "G1", "Pass", request={"path": {}, "query": {}, "headers": {}, "body": {"a": 1}})
    text = format_test_data(result)
    assert "Path params" not in text  # empty -- stripped, not shown as noise
    assert "Query" not in text
    assert "Body" in text
    assert '"a": 1' in text  # pretty-printed


def test_test_data_never_crashes_on_a_fully_empty_request():
    # A request with no path/query/headers/body AND no endpoint metadata --
    # must not raise (this was an IndexError until fixed: `parts[0]` on an
    # empty list).
    result = _result("x", "G1", "Pass", request={"path": {}, "query": {}, "headers": {}, "body": None})
    result["metadata"] = {}
    text = format_test_data(result)
    assert text  # doesn't raise, produces *something* readable


def test_test_data_shows_nonempty_path_and_headers():
    result = _result(
        "x",
        "G1",
        "Pass",
        request={"path": {"id": "w1"}, "query": {}, "headers": {"X-Key": "***REDACTED***"}, "body": None},
    )
    text = format_test_data(result)
    assert "Path params" in text
    assert "w1" in text
    assert "Headers" in text
    assert "REDACTED" in text


def test_row_height_grows_with_content_and_is_capped():
    short_row = {"Test Data": "one line"}
    tall_row = {"Test Data": "\n".join(f"line {i}" for i in range(50))}
    widths = {name: width for name, width in TEST_CASES_COLUMNS}
    short_height = _estimate_row_height(short_row, widths)
    tall_height = _estimate_row_height(tall_row, widths)
    assert tall_height > short_height
    assert tall_height <= 260  # capped, never absurdly tall


def test_build_report_from_template_preserves_untouched_sheets(tmp_path):
    from openpyxl import Workbook

    template_path = tmp_path / "custom.xlsx"
    wb = Workbook()
    wb.active.title = "Dashboard"
    wb.create_sheet("Test Cases")
    wb["Test Cases"].append(
        ["Test Case ID", "Module", "Test Scenario", "Test Case Description", "Test Data", "Expected Result", "Actual Result", "Status", "Endpoint (Method + Path)", "Basis"]
    )
    wb.create_sheet("Bug Tracking")["A1"] = "human notes, do not touch"
    wb.create_sheet("Read Me")["A1"] = "instructions"
    wb.save(template_path)

    results = [_result("op1.happy", "G1", "Pass")]
    out_wb = build_report(results, template_path=template_path)
    assert out_wb["Bug Tracking"]["A1"].value == "human notes, do not touch"
    assert out_wb["Read Me"]["A1"].value == "instructions"
    assert out_wb["Test Cases"].max_row == 2  # header + 1 row


# -- hostile / odd values must not abort or poison the workbook ---------------


def test_illegal_control_characters_and_formula_text_are_stored_safely(tmp_path):
    from openpyxl import load_workbook

    result = _result(
        "=cmd.case", "G1", "Fail",
        response={"status": 500, "headers": {}, "body": "\x1b[31mred\x00 =HYPERLINK(\"http://x\")"},
        error="=1+1\x01",
    )
    result["metadata"]["endpoint"] = "=GET /x"
    wb = build_report([result])
    path = tmp_path / "r.xlsx"
    wb.save(path)  # IllegalCharacterError before the fix

    cell = load_workbook(path)["Test Cases"]["A2"]
    assert cell.value == "=cmd.case"
    assert cell.data_type == "s"  # literal text, never a live formula


def test_ui_failure_text_over_the_cell_limit_is_truncated():
    result = _result("ui.page.x.loads", "U1", "Fail", response=None, error="e" * 40000)
    wb = build_report([result])
    assert max(len(str(c.value)) for row in wb["Test Cases"].iter_rows() for c in row if c.value) <= 32767


def test_dashboard_failure_breakdown_adds_up_for_recorded_causes():
    results = [
        _result("a", "G1", "Fail", cause="API behavior"),
        _result("b", "G1", "Fail", cause="contract mismatch"),
        _result("c", "G1", "Fail", cause="test data"),
    ]
    wb = build_report(results)
    rows = [(r[0], r[1]) for r in wb["Dashboard"].iter_rows(values_only=True) if r[0]]
    start = next(i for i, r in enumerate(rows) if r[0] == "FAILURES BY ROOT CAUSE")
    counted = sum(v for label, v in rows[start + 1:start + 7] if isinstance(v, int))
    assert counted == 3
    # API-behavior and contract failures are findings; a test-data problem is not.
    assert wb["Bug Tracking"].max_row == 3


def test_newer_rules_have_a_readable_scenario_and_expected_result():
    for rule in ("G14", "G15", "G16", "G17", "G18", "G19", "G20", "G21"):
        row = result_to_row(_result(f"x.{rule}", rule, "Pass", expected_status=None))
        assert row["Test Scenario"] != rule
        assert row["Test Case Description"]
        assert row["Expected Result"]


# -- a filtered run says so on the Dashboard ----------------------------------


def _dashboard_text(workbook):
    return "\n".join(
        str(cell.value) for row in workbook["Dashboard"].iter_rows() for cell in row if cell.value is not None
    )


def test_a_partial_run_is_labelled_on_the_dashboard_and_a_full_run_is_not():
    results = [{
        "test_id": "a.happy", "operation_id": "a", "rule": "G1", "status": "Pass", "expected_status": 200,
        "actual_status": 200, "request": {}, "response": None, "error": None, "metadata": {}, "evidence": {},
    }]
    from vqa.reporting.excel import build_report

    partial = _dashboard_text(build_report(results, partial_note="filtered with pytest -k happy"))
    full = _dashboard_text(build_report(results))

    assert "PARTIAL RUN" in partial and "-k happy" in partial
    assert "PARTIAL RUN" not in full
