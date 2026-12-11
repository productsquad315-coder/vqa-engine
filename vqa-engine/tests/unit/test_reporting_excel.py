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
    ]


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
