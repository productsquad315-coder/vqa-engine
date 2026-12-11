"""Fills the standard Excel QA tracker from results.json.

Reads results.json ONLY -- every column is filled from data already present
in a result row; nothing here re-consults the spec or config (that's why
runner.py stamps `module`/`endpoint` into each result's metadata at capture
time -- see execution/runner.py).

Implementation note on the "default template": the build doc asks for a
bundled default_template.xlsx when a project supplies none. Rather than
maintaining an opaque binary fixture, `build_default_template()` generates
an equivalent workbook programmatically (same sheets, same columns, same
Dashboard formula shape) -- easier to keep correct and to unit-test, and
functionally identical for a QA project that doesn't supply its own
template.

Row-summarization (locked rule): for each operation's G2, G3, or G6
rule-group specifically (never G1, never declared cases, never mixed), if the group
has more than `summary_threshold` rows AND every row in it Passed, collapse
it into one summary row in "Test Cases" and move the full per-row detail to
"Generated Checks". A single Fail or Blocked row anywhere in the group
cancels summarization for that whole group -- every row is written
individually instead, so a real problem can never hide inside a count.

V2 formatting pass (see MEMORY: QA-engineer feedback on the ScendQR pilot --
"the xlsx format and the way the report is written is horrible"): rows now
carry a genuinely readable Test Scenario distinct from its Description,
Test Data/Actual Result are pretty-printed multi-line JSON with empty
noise stripped rather than a single dense compact line, row heights are
estimated so wrapped content is actually visible without a manual resize,
column widths are set explicitly, headers are styled, and JSON columns use
a monospace font.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.worksheet import Worksheet

from .classification import (
    APPLICATION_DEFECT,
    AUTH_CREDENTIAL,
    ENVIRONMENT_CONFIG,
    blocked_root_cause,
    classify_root_cause,
    default_priority,
    default_severity,
)

# (header, width in Excel "characters" units)
TEST_CASES_COLUMNS: list[tuple[str, int]] = [
    ("Test Case ID", 34),
    ("Module", 16),
    ("Test Scenario", 46),
    ("Test Case Description", 40),
    ("Test Data", 55),
    ("Expected Result", 30),
    ("Actual Result", 55),
    ("Status", 13),
    ("Endpoint (Method + Path)", 30),
    ("Basis", 28),
]
TEST_CASES_COLUMN_NAMES = [name for name, _ in TEST_CASES_COLUMNS]

BUG_TRACKING_COLUMNS: list[tuple[str, int]] = [
    ("Bug ID", 14),
    ("Module", 16),
    ("Summary", 46),
    ("Repro Steps", 50),
    ("Expected", 30),
    ("Actual", 40),
    ("Severity", 12),
    ("Priority", 10),
    ("Status", 12),
    ("Environment", 14),
    ("Test Case ID", 30),
    ("Root Cause / Notes", 40),
]
BUG_TRACKING_COLUMN_NAMES = [name for name, _ in BUG_TRACKING_COLUMNS]

COMMITMENTS_COLUMNS: list[tuple[str, int]] = [
    ("Commitment ID", 16),
    ("What was asked for / promised", 50),
    ("Verdict", 14),
    ("Test Case IDs", 30),
    ("Bug IDs", 20),
    ("Notes", 40),
]
COMMITMENTS_COLUMN_NAMES = [name for name, _ in COMMITMENTS_COLUMNS]

EXCEL_CELL_CHAR_LIMIT = 32767
_PRETTY_BODY_CHAR_LIMIT = 900  # beyond this, switch to a {"__keys__": [...]} summary
_GROUPABLE_RULES = ("G2", "G3", "G6")
_MONOSPACE_COLUMNS = {"Test Data", "Actual Result"}

_HEADER_FILL = PatternFill(start_color="2F5496", end_color="2F5496", fill_type="solid")
_HEADER_FONT = Font(bold=True, color="FFFFFF", size=11)
_MONOSPACE_FONT = Font(name="Consolas", size=9)
_DEFAULT_FONT = Font(name="Calibri", size=10)
_THIN_BORDER = Border(
    left=Side(style="thin", color="D9D9D9"),
    right=Side(style="thin", color="D9D9D9"),
    top=Side(style="thin", color="D9D9D9"),
    bottom=Side(style="thin", color="D9D9D9"),
)

_STATUS_FILL = {
    "Pass": PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid"),
    "Fail": PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid"),
    "Blocked": PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid"),
    "Not Executed": PatternFill(start_color="D9D9D9", end_color="D9D9D9", fill_type="solid"),
    "EngineError": PatternFill(start_color="E4C7FF", end_color="E4C7FF", fill_type="solid"),
}
_STATUS_FONT = {
    "Pass": Font(name="Calibri", size=10, color="006100", bold=True),
    "Fail": Font(name="Calibri", size=10, color="9C0006", bold=True),
    "Blocked": Font(name="Calibri", size=10, color="9C6500", bold=True),
    "Not Executed": Font(name="Calibri", size=10, color="595959", bold=True),
    "EngineError": Font(name="Calibri", size=10, color="5A2D82", bold=True),
}

_ROW_HEIGHT_PER_LINE = 13.5
_ROW_HEIGHT_MIN = 16
_ROW_HEIGHT_MAX = 260
# Roughly how many characters fit on one wrapped line per Excel "width unit"
# at the font sizes used here -- an approximation, not pixel-exact, but
# enough to keep long unbroken lines (e.g. a single-line JSON fallback) from
# rendering squashed into one visual row.
_CHARS_PER_WIDTH_UNIT = 1.7


def build_default_template() -> Workbook:
    wb = Workbook()
    dashboard = wb.active
    dashboard.title = "Dashboard"
    _init_dashboard_sheet(dashboard)

    test_cases = wb.create_sheet("Test Cases")
    _write_header(test_cases, TEST_CASES_COLUMNS)

    generated_checks = wb.create_sheet("Generated Checks")
    _write_header(generated_checks, TEST_CASES_COLUMNS)

    bug_tracking = wb.create_sheet("Bug Tracking")
    _write_header(bug_tracking, BUG_TRACKING_COLUMNS)

    commitments = wb.create_sheet("Commitments Coverage")
    _write_header(commitments, COMMITMENTS_COLUMNS)
    return wb


def _write_header(ws: Worksheet, columns: list[tuple[str, int]]) -> None:
    for col_idx, (name, width) in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=col_idx, value=name)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = _THIN_BORDER
        ws.column_dimensions[cell.column_letter].width = width
    ws.row_dimensions[1].height = 22
    ws.freeze_panes = "B2"  # header row AND Test Case ID column both stay visible


def _init_dashboard_sheet(ws: Worksheet) -> None:
    """Title only -- the summary itself is written by `_populate_dashboard`
    once real results exist, as LITERAL values, not formulas: a report read
    by another tool (not opened in Excel) must not show blank summary
    numbers just because nothing ever recalculated the formulas."""
    ws["A1"] = "Test Execution Summary"
    ws["A1"].font = Font(bold=True, size=16, color="2F5496")
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 42
    ws.sheet_view.showGridLines = False


def _kv_row(ws: Worksheet, row: int, label: str, value: Any, bold_value: bool = False) -> int:
    label_cell = ws.cell(row=row, column=1, value=label)
    label_cell.font = Font(bold=True, size=11)
    label_cell.alignment = Alignment(vertical="top")
    value_cell = ws.cell(row=row, column=2, value=value)
    value_cell.font = Font(size=11, bold=bold_value)
    value_cell.alignment = Alignment(vertical="top", wrap_text=True, horizontal="left")
    return row + 1


def _section_row(ws: Worksheet, row: int, text: str) -> int:
    cell = ws.cell(row=row, column=1, value=text.upper())
    cell.font = Font(bold=True, size=12, color="FFFFFF")
    cell.fill = _HEADER_FILL
    ws.cell(row=row, column=2).fill = _HEADER_FILL
    return row + 1


def _status_counts(results: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return counts


def _populate_dashboard(
    ws: Worksheet,
    results: list[dict[str, Any]],
    failure_categories: Optional[dict[str, dict[str, str]]] = None,
) -> None:
    counts = _status_counts(results)
    total = len(results)
    passed = counts.get("Pass", 0)
    failed = counts.get("Fail", 0)
    blocked = counts.get("Blocked", 0)
    not_executed = counts.get("Not Executed", 0)
    engine_errors = counts.get("EngineError", 0)

    fail_results = [r for r in results if r["status"] == "Fail"]
    categories: dict[str, list[dict[str, Any]]] = {AUTH_CREDENTIAL: [], ENVIRONMENT_CONFIG: [], APPLICATION_DEFECT: []}
    for r in fail_results:
        category = classify_root_cause(r, failure_categories) or APPLICATION_DEFECT
        categories.setdefault(category, []).append(r)

    blocked_results = [r for r in results if r["status"] == "Blocked"]
    blocked_groups: dict[str, list[str]] = {}
    for r in blocked_results:
        blocked_groups.setdefault(blocked_root_cause(r), []).append(r["test_id"])

    row = 3
    row = _section_row(ws, row, "Test execution summary")
    row = _kv_row(ws, row, "Total test cases", total, bold_value=True)
    row = _kv_row(ws, row, "Passed", passed)
    row = _kv_row(ws, row, "Failed", failed)
    row = _kv_row(ws, row, "Blocked", blocked)
    row = _kv_row(ws, row, "Not Executed", not_executed)
    if engine_errors:
        row = _kv_row(ws, row, "Engine Errors (bug in the QA engine itself, not the API)", engine_errors)
    pass_rate = f"{(passed / total * 100):.1f}%" if total else "n/a"
    row = _kv_row(ws, row, "Pass rate", pass_rate, bold_value=True)

    row += 1
    row = _section_row(ws, row, "Failures by root cause")
    if not fail_results:
        row = _kv_row(ws, row, "(none)", "")
    else:
        row = _kv_row(ws, row, f"{AUTH_CREDENTIAL} (caller's own credentials/token)", len(categories.get(AUTH_CREDENTIAL, [])))
        row = _kv_row(ws, row, f"{ENVIRONMENT_CONFIG} (service misconfigured, not the request)", len(categories.get(ENVIRONMENT_CONFIG, [])))
        row = _kv_row(ws, row, f"{APPLICATION_DEFECT} (see Bug Tracking sheet)", len(categories.get(APPLICATION_DEFECT, [])))

    row += 1
    row = _section_row(ws, row, "Blocked, grouped by root cause")
    if not blocked_groups:
        row = _kv_row(ws, row, "(none)", "")
    else:
        for cause, test_ids in sorted(blocked_groups.items(), key=lambda kv: -len(kv[1])):
            label = f"Blocked by: {cause}"
            row = _kv_row(ws, row, label, f"{len(test_ids)} test(s) -- " + ", ".join(test_ids[:6]) + (", ..." if len(test_ids) > 6 else ""))

    row += 1
    row = _section_row(ws, row, "Top issues (application defects, highest count first)")
    app_defects = categories.get(APPLICATION_DEFECT, [])
    by_operation: dict[str, int] = {}
    for r in app_defects:
        by_operation[r["operation_id"]] = by_operation.get(r["operation_id"], 0) + 1
    top = sorted(by_operation.items(), key=lambda kv: -kv[1])[:5]
    if not top:
        row = _kv_row(ws, row, "(none)", "")
    else:
        for operation_id, n in top:
            row = _kv_row(ws, row, operation_id, f"{n} failing check(s) -- see Bug Tracking sheet")

    row += 1
    row = _section_row(ws, row, "Out of scope / not executed this run")
    not_covered = [r["test_id"] for r in results if r["status"] == "Not Executed"]
    if not not_covered:
        row = _kv_row(ws, row, "(none)", "")
    else:
        row = _kv_row(ws, row, f"{len(not_covered)} test(s)", ", ".join(not_covered[:10]) + (", ..." if len(not_covered) > 10 else ""))


def load_template(template_path: Optional[Path]) -> Workbook:
    if template_path is not None and Path(template_path).is_file():
        return load_workbook(template_path)
    return build_default_template()


# -- results.json -> report rows --------------------------------------------


def _strip_empty(value: Any) -> Any:
    """Drops empty dicts/lists/None recursively -- an empty {} in every
    row's Test Data column is noise, not information."""
    if isinstance(value, dict):
        cleaned = {k: _strip_empty(v) for k, v in value.items()}
        return {k: v for k, v in cleaned.items() if v not in ({}, [], None)}
    if isinstance(value, list):
        return [_strip_empty(v) for v in value if v not in ({}, [], None)]
    return value


def _pretty_json(value: Any, limit: int = _PRETTY_BODY_CHAR_LIMIT) -> str:
    if value in (None, {}, []):
        return "(none)"
    cleaned = _strip_empty(value)
    text = json.dumps(cleaned, indent=2, sort_keys=True, ensure_ascii=False)
    if len(text) <= limit:
        return text
    if isinstance(cleaned, dict):
        keys_summary = json.dumps({"__keys__": sorted(cleaned.keys())}, indent=2)
        return f"{keys_summary}\n(full body truncated -- {len(text)} chars; see this run's results.json)"
    return text[:limit] + f"\n...(truncated -- {len(text)} chars total)"


def _truncate_for_excel(text: str) -> str:
    if len(text) <= EXCEL_CELL_CHAR_LIMIT:
        return text
    note = "\n...(truncated; full data in this run's results.json)"
    return text[: EXCEL_CELL_CHAR_LIMIT - len(note)] + note


def format_actual_result(result: dict[str, Any]) -> str:
    response = result.get("response")
    if response is None:
        observed = (result.get("metadata") or {}).get("observed")  # what a UI check saw
        reason = result.get("error") or observed or result["status"]
        text = f"[{result['status']}] {reason}"
        metadata = result.get("metadata") or {}
        # Relative to the report, which sits in the same run folder. Order
        # matters only for which one the cell's single hyperlink picks (see
        # _link_screenshot) -- richest-last.
        for label, key in (("Screenshot", "screenshot"), ("Video", "video"), ("Trace", "trace")):
            path = metadata.get(key)
            if path:
                text += f"\n{label}: {path}"
        return text
    status = response["status"]
    latency = result.get("elapsed_ms")
    latency_str = f"{latency:.1f}ms" if latency is not None else "unknown latency"
    header = f"HTTP {status}  ({latency_str})"
    body = _pretty_json(response.get("body"))
    text = f"{header}\n{body}"
    if result.get("error"):
        text += f"\n\n! {result['error']}"
    return _truncate_for_excel(text)


_ARTIFACT_LINE = re.compile(r"\n(?:Screenshot|Video|Trace): (\S+)")


def _link_screenshot(cell, text: str) -> None:
    """Make a cell with one or more 'Screenshot/Video/Trace: <path>' lines a
    clickable link to the richest artifact present (a trace over a video
    over a screenshot -- a cell only gets one hyperlink). Paths are relative
    to the workbook (same run folder), so the link keeps working if the
    whole folder is moved or zipped."""
    matches = _ARTIFACT_LINE.findall(text or "")
    if matches:
        cell.hyperlink = matches[-1]


def _format_ui_test_data(result: dict[str, Any], endpoint: str) -> str:
    from ..ui.steps import describe_step

    metadata = result.get("metadata") or {}
    lines = [endpoint or f"UI {metadata.get('page', '/')}"]
    steps = (result.get("request") or {}).get("steps") or []
    if steps:
        lines.append("")
        lines.extend(f"{i}. {describe_step(step)}" for i, step in enumerate(steps, start=1))
    elif metadata.get("check"):
        lines.append(f"check: {metadata['check']}")
    return "\n".join(lines)


_UI_PAGE_COPY = {
    "U1": ("Page loads", "{page} returns a non-error HTTP status", "HTTP status below 400"),
    "U2": ("Console is clean", "{page} logs no JavaScript errors or uncaught exceptions while loading", "0 console errors"),
    "U3": ("No failed requests", "nothing {page} requests fails or returns a 4xx/5xx status", "0 failed requests"),
    "U4": (
        "Accessible",
        "{page} has no axe-core accessibility violations at or above the configured impact",
        "0 serious accessibility violations",
    ),
}


def format_test_data(result: dict[str, Any]) -> str:
    request = result.get("request") or {}
    endpoint = (result.get("metadata") or {}).get("endpoint", "")  # e.g. "POST /api/v1/codes"
    if (result.get("metadata") or {}).get("kind") in ("ui_page", "ui_case"):
        return _truncate_for_excel(_format_ui_test_data(result, endpoint))
    parts = [endpoint] if endpoint else []
    for label, key in (("Path params", "path"), ("Query", "query"), ("Headers", "headers"), ("Body", "body")):
        value = _strip_empty(request.get(key))
        if value in (None, {}, [], ""):
            continue
        parts.append(f"{label}:\n{_pretty_json(value)}")
    text = "\n\n".join(parts) if parts else "(no path/query/headers/body)"
    return _truncate_for_excel(text)


def _test_scenario(result: dict[str, Any]) -> str:
    """A short, human sentence: what is this test actually verifying?"""
    metadata = result.get("metadata") or {}
    rule = result["rule"]
    op = result["operation_id"]
    expected = result.get("expected_status")

    if rule == "G1":
        return f"Happy path: a valid {op} request succeeds (expects HTTP {expected})"
    if rule == "G2":
        field = metadata.get("field", "?")
        edge = metadata.get("edge", "?")
        in_range = edge in ("at_min", "at_max")
        verdict = "is accepted" if in_range else "is rejected"
        edge_phrase = {
            "below_min": "just below the minimum",
            "at_min": "at the minimum",
            "at_max": "at the maximum",
            "above_max": "just above the maximum",
        }.get(edge, edge)
        return f"Boundary: {field} {edge_phrase} {verdict} (expects HTTP {expected})"
    if rule == "G3":
        field = metadata.get("field", "?")
        return f"Required field missing: {op} without {field} is rejected (expects HTTP {expected})"
    if rule == "G6":
        field = metadata.get("field", "?")
        variant = metadata.get("variant", "?")
        variant_phrase = {
            "wrong_type": f"{field} set to a value of the wrong type",
            "invalid_enum": f"{field} set to a value not in its allowed enum",
            "null": f"{field} set to explicit null",
            "empty": f"{field} set to an empty string",
            "omitted": f"optional {field} left out entirely",
        }.get(variant, f"{field} ({variant})")
        verdict = "still succeeds" if variant in ("omitted", "empty") else "is rejected"
        return f"Invalid value: {variant_phrase} {verdict} (expects HTTP {expected})"
    if rule == "G7":
        resource = metadata.get("resource_name", "?")
        return (
            f"Cross-tenant isolation: a resource of type {resource!r} created by one tenant is "
            f"unreadable by a different tenant (matches a genuine not-found response)"
        )
    if rule == "G8":
        return f"Idempotency: calling {op} twice with the identical request returns HTTP {expected} the second time"
    if rule == "G9":
        fixture = metadata.get("fixture_name", "?")
        return (
            f"Transactional integrity: forcing fixture {fixture!r} to fail partway through leaves no "
            f"stuck/orphaned resource -- a retry either recovers cleanly or hits a documented conflict"
        )
    if rule == "G10":
        return f"Documented example: replaying the spec's own example request/response for {op} still holds (expects HTTP {expected})"
    if rule == "G12":
        what = {"truncated": "a truncated JSON body", "not_json": "a body that isn't JSON at all"}.get(
            metadata.get("variant", ""), "an unparseable body"
        )
        return f"Malformed body: {op} sent {what} is rejected with a client error (any 4xx), not accepted or crashed on"
    if rule == "G13":
        what = {
            "no_auth": "with its credentials removed entirely",
            "invalid_auth": "with an invalid credential",
        }.get(metadata.get("variant", ""), "without valid credentials")
        return f"Auth enforcement: {op} called {what} is rejected (HTTP 401 or 403), not silently accepted"
    if rule in _UI_PAGE_COPY:
        title, what, _expected = _UI_PAGE_COPY[rule]
        return f"{title}: {what.format(page=metadata.get('page', '/'))}"
    if rule == "ui_case":
        return metadata.get("case_name", result["test_id"])
    if rule == "declared_case":
        return metadata.get("case_name", result["test_id"])
    return rule


def _test_case_description(result: dict[str, Any]) -> str:
    """Extra technical detail, distinct from the Test Scenario sentence."""
    metadata = result.get("metadata") or {}
    rule = result["rule"]

    if rule == "G1":
        return f"Rule: G1 (auto-generated happy path) | Operation: {result['operation_id']}"
    if rule == "G2":
        return (
            f"Rule: G2 (auto-generated boundary) | Field: {metadata.get('field', '?')} | "
            f"Edge: {metadata.get('edge', '?')}"
        )
    if rule == "G3":
        return f"Rule: G3 (auto-generated required-field) | Field: {metadata.get('field', '?')}"
    if rule == "G6":
        return (
            f"Rule: G6 (auto-generated invalid value) | Field: {metadata.get('field', '?')} | "
            f"Variant: {metadata.get('variant', '?')}"
        )
    if rule == "G7":
        return f"Rule: G7 (auto-generated cross-tenant isolation) | Resource: {metadata.get('resource_name', '?')}"
    if rule == "G8":
        first_call = metadata.get("first_call") or {}
        return (
            f"Rule: G8 (auto-generated idempotency) | First call: HTTP {first_call.get('status', '?')} | "
            f"Repeat call expected: HTTP {metadata.get('first_call_expected_status', '?')} then a conflict"
        )
    if rule == "G9":
        steps_seen = metadata.get("steps") or []
        return (
            f"Rule: G9 (auto-generated partial-failure/transactional integrity) | "
            f"Fixture: {metadata.get('fixture_name', '?')} | Calls made: {len(steps_seen)}"
        )
    if rule == "G10":
        return f"Rule: G10 (auto-generated documented-example replay) | Operation: {result['operation_id']}"
    if rule == "G12":
        return (
            f"Rule: G12 (auto-generated malformed body) | Operation: {result['operation_id']} | "
            f"Variant: {metadata.get('variant', '?')}"
        )
    if rule == "G13":
        return (
            f"Rule: G13 (auto-generated auth enforcement) | Operation: {result['operation_id']} | "
            f"Variant: {metadata.get('variant', '?')}"
        )
    if rule in _UI_PAGE_COPY:
        return f"Rule: {rule} (auto-generated browser check) | Page: {metadata.get('page', '/')}"
    if rule == "ui_case":
        steps = (result.get("request") or {}).get("steps") or []
        repeat = metadata.get("repeat", 1)
        runs = f" | Repeated {repeat}x, needs {metadata.get('required_passes', repeat)} passing" if repeat > 1 else ""
        return f"Declared UI case ({len(steps)} steps) | Page: {metadata.get('page', '/')}{runs}"
    if rule == "declared_case":
        kind = metadata.get("kind", "single")
        if kind == "workflow":
            steps = metadata.get("workflow_steps") or []
            return f"Declared case (workflow, {len(steps)} steps) | Operation chain: " + " -> ".join(
                s.get("operation", "?") for s in steps
            )
        return f"Declared case (single call) | Operation: {result['operation_id']}"
    return ""


def _expected_result(result: dict[str, Any]) -> str:
    metadata = result.get("metadata") or {}
    if result["rule"] in _UI_PAGE_COPY:
        return _UI_PAGE_COPY[result["rule"]][2]
    if result["rule"] == "ui_case":
        steps = (result.get("request") or {}).get("steps") or []
        repeat = metadata.get("repeat", 1)
        needed = metadata.get("required_passes", repeat)
        text = f"All {len(steps)} steps succeed"
        return text if repeat == 1 else f"{text} in at least {needed} of {repeat} runs"
    expect = metadata.get("expect")
    if expect:
        status_range = expect.get("status_range")
        if status_range:
            parts = [f"HTTP {status_range[0]}-{status_range[1]} (any client error)"]
        else:
            parts = [f"HTTP {expect.get('status')}"]
        if expect.get("body"):
            parts.append(_pretty_json(expect["body"]))
        return "\n".join(parts)
    if result.get("expected_status") is not None:
        return f"HTTP {result['expected_status']}"
    return ""


def result_to_row(result: dict[str, Any]) -> dict[str, str]:
    metadata = result.get("metadata") or {}
    return {
        "Test Case ID": result["test_id"],
        "Module": metadata.get("module", ""),
        "Test Scenario": _test_scenario(result),
        "Test Case Description": _test_case_description(result),
        "Test Data": format_test_data(result),
        "Expected Result": _expected_result(result),
        "Actual Result": format_actual_result(result),
        "Status": result["status"],
        "Endpoint (Method + Path)": metadata.get("endpoint", ""),
        "Basis": metadata.get("source") or "",
    }


def _group_key(result: dict[str, Any]) -> Optional[tuple[str, str]]:
    if result["rule"] in _GROUPABLE_RULES:
        return (result["operation_id"], result["rule"])
    return None


def _group_label(rule: str) -> str:
    return {"G2": "Boundary checks", "G3": "Missing required fields", "G6": "Invalid value checks"}[rule]


def plan_rows(results: list[dict[str, Any]], summary_threshold: int) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Returns (test_cases_rows, generated_checks_rows), in results order,
    with G2/G3 groups summarized where the locked rule allows it."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    order: list[Any] = []  # either a result dict, or a group key (first occurrence)
    seen_groups: set[tuple[str, str]] = set()

    for result in results:
        key = _group_key(result)
        if key is None:
            order.append(result)
        else:
            groups.setdefault(key, []).append(result)
            if key not in seen_groups:
                seen_groups.add(key)
                order.append(key)

    test_case_rows: list[dict[str, str]] = []
    generated_checks_rows: list[dict[str, str]] = []

    for item in order:
        if isinstance(item, tuple):
            group = groups[item]
            all_passed = all(r["status"] == "Pass" for r in group)
            if len(group) > summary_threshold and all_passed:
                operation_id, rule = item
                summary = {
                    "Test Case ID": f"{operation_id}.{rule}.summary",
                    "Module": (group[0].get("metadata") or {}).get("module", ""),
                    "Test Scenario": f"{_group_label(rule)} for {operation_id}: "
                    f"{len(group)} checks, all {len(group)} passed",
                    "Test Case Description": "Full per-check detail moved to the "
                    "'Generated Checks' sheet (this group exceeded the summary threshold "
                    "and every row passed).",
                    "Test Data": "See Generated Checks sheet",
                    "Expected Result": "",
                    "Actual Result": "",
                    "Status": "Pass",
                    "Endpoint (Method + Path)": (group[0].get("metadata") or {}).get("endpoint", ""),
                    "Basis": "",
                }
                test_case_rows.append(summary)
                generated_checks_rows.extend(result_to_row(r) for r in group)
            else:
                test_case_rows.extend(result_to_row(r) for r in group)
        else:
            test_case_rows.append(result_to_row(item))

    return test_case_rows, generated_checks_rows


def _estimate_row_height(row: dict[str, str], column_widths: dict[str, int]) -> float:
    max_lines = 1
    for column_name, text in row.items():
        if not text:
            continue
        width = column_widths.get(column_name, 20)
        chars_per_line = max(int(width * _CHARS_PER_WIDTH_UNIT), 10)
        lines = 0
        for physical_line in str(text).split("\n"):
            lines += max(1, -(-len(physical_line) // chars_per_line))  # ceil div
        max_lines = max(max_lines, lines)
    height = max_lines * _ROW_HEIGHT_PER_LINE
    return max(_ROW_HEIGHT_MIN, min(height, _ROW_HEIGHT_MAX))


def _write_rows(ws: Worksheet, rows: list[dict[str, str]]) -> None:
    column_widths = {name: width for name, width in TEST_CASES_COLUMNS}
    for row_idx, row in enumerate(rows, start=2):
        for col_idx, column_name in enumerate(TEST_CASES_COLUMN_NAMES, start=1):
            value = row.get(column_name, "")
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = Alignment(wrap_text=True, vertical="top", horizontal="left")
            cell.border = _THIN_BORDER
            cell.font = _MONOSPACE_FONT if column_name in _MONOSPACE_COLUMNS else _DEFAULT_FONT
            if column_name == "Actual Result":
                _link_screenshot(cell, value)

        status = row.get("Status")
        status_cell = ws.cell(row=row_idx, column=TEST_CASES_COLUMN_NAMES.index("Status") + 1)
        fill = _STATUS_FILL.get(status)
        if fill is not None:
            status_cell.fill = fill
            status_cell.font = _STATUS_FONT.get(status, _DEFAULT_FONT)
        status_cell.alignment = Alignment(horizontal="center", vertical="center")

        # Zebra striping on non-JSON columns for readability across a long sheet.
        if row_idx % 2 == 0:
            stripe = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
            for col_idx, column_name in enumerate(TEST_CASES_COLUMN_NAMES, start=1):
                if column_name not in _MONOSPACE_COLUMNS and column_name != "Status":
                    ws.cell(row=row_idx, column=col_idx).fill = stripe

        ws.row_dimensions[row_idx].height = _estimate_row_height(row, column_widths)


def build_bug_rows(
    results: list[dict[str, Any]], failure_categories: Optional[dict[str, dict[str, str]]] = None
) -> tuple[list[dict[str, str]], dict[str, str]]:
    """One row per Fail result classified as `application defect` -- auth
    and environment/config failures are counted on the Dashboard but don't
    get a Bug Tracking row of their own (they're not application bugs).
    Returns (rows, {test_id: bug_id}) so callers (Commitments Coverage) can
    link a failing test back to the bug it produced."""
    rows: list[dict[str, str]] = []
    bug_id_by_test_id: dict[str, str] = {}
    n = 0
    for result in results:
        category = classify_root_cause(result, failure_categories)
        if category != APPLICATION_DEFECT:
            continue
        n += 1
        bug_id = f"BUG-{n:03d}"
        bug_id_by_test_id[result["test_id"]] = bug_id
        metadata = result.get("metadata") or {}
        response = result.get("response") or {}
        rows.append(
            {
                "Bug ID": bug_id,
                "Module": metadata.get("module", ""),
                "Summary": _test_scenario(result),
                "Repro Steps": format_test_data(result),
                "Expected": _expected_result(result),
                "Actual": format_actual_result(result),
                "Severity": default_severity(result, category),
                "Priority": default_priority(result, category),
                "Status": "Open",
                "Environment": metadata.get("endpoint", ""),
                "Test Case ID": result["test_id"],
                "Root Cause / Notes": result.get("error") or f"HTTP {response.get('status', '?')}",
            }
        )
    return rows, bug_id_by_test_id


def build_commitments_rows(
    commitments: list[dict[str, Any]],
    results: list[dict[str, Any]],
    bug_id_by_test_id: dict[str, str],
) -> list[dict[str, str]]:
    results_by_id = {r["test_id"]: r for r in results}
    rows: list[dict[str, str]] = []
    for commitment in commitments:
        test_ids = commitment.get("test_ids") or []
        matched = [results_by_id[tid] for tid in test_ids if tid in results_by_id]
        if not matched:
            verdict = "Not tested"
        elif any(r["status"] == "Fail" for r in matched):
            verdict = "Fail"
        elif all(r["status"] == "Pass" for r in matched):
            verdict = "Pass"
        else:
            verdict = "Partial"
        bug_ids = sorted({bug_id_by_test_id[r["test_id"]] for r in matched if r["test_id"] in bug_id_by_test_id})
        rows.append(
            {
                "Commitment ID": commitment.get("id", ""),
                "What was asked for / promised": commitment.get("text", ""),
                "Verdict": verdict,
                "Test Case IDs": ", ".join(test_ids),
                "Bug IDs": ", ".join(bug_ids),
                "Notes": commitment.get("notes", ""),
            }
        )
    return rows


def _write_simple_rows(ws: Worksheet, rows: list[dict[str, str]], columns: list[tuple[str, int]]) -> None:
    column_names = [name for name, _ in columns]
    column_widths = {name: width for name, width in columns}
    status_col = "Status" if "Status" in column_names else ("Verdict" if "Verdict" in column_names else None)
    severity_col = "Severity" if "Severity" in column_names else None
    _STATUS_LIKE_FILL = {**_STATUS_FILL, "Open": _STATUS_FILL["Fail"], "Not tested": _STATUS_FILL["Not Executed"], "Partial": _STATUS_FILL["Blocked"]}
    _STATUS_LIKE_FONT = {**_STATUS_FONT, "Open": _STATUS_FONT["Fail"], "Not tested": _STATUS_FONT["Not Executed"], "Partial": _STATUS_FONT["Blocked"]}

    for row_idx, row in enumerate(rows, start=2):
        for col_idx, column_name in enumerate(column_names, start=1):
            value = row.get(column_name, "")
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = Alignment(wrap_text=True, vertical="top", horizontal="left")
            cell.border = _THIN_BORDER
            cell.font = _DEFAULT_FONT
            if column_name == "Actual":
                _link_screenshot(cell, value)

        if status_col:
            status_value = row.get(status_col)
            col_idx = column_names.index(status_col) + 1
            status_cell = ws.cell(row=row_idx, column=col_idx)
            fill = _STATUS_LIKE_FILL.get(status_value)
            if fill is not None:
                status_cell.fill = fill
                status_cell.font = _STATUS_LIKE_FONT.get(status_value, _DEFAULT_FONT)
            status_cell.alignment = Alignment(horizontal="center", vertical="center")

        if severity_col:
            col_idx = column_names.index(severity_col) + 1
            ws.cell(row=row_idx, column=col_idx).alignment = Alignment(horizontal="center", vertical="center")

        if row_idx % 2 == 0:
            stripe = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
            for col_idx, column_name in enumerate(column_names, start=1):
                if column_name not in (status_col, severity_col):
                    ws.cell(row=row_idx, column=col_idx).fill = stripe

        ws.row_dimensions[row_idx].height = _estimate_row_height(row, column_widths)


def build_report(
    results: list[dict[str, Any]],
    summary_threshold: int = 10,
    template_path: Optional[Path] = None,
    failure_categories: Optional[dict[str, dict[str, str]]] = None,
    commitments: Optional[list[dict[str, Any]]] = None,
) -> Workbook:
    using_default_template = template_path is None or not Path(template_path).is_file()
    wb = load_template(template_path)

    if "Test Cases" not in wb.sheetnames:
        ws = wb.create_sheet("Test Cases")
        _write_header(ws, TEST_CASES_COLUMNS)
    test_cases_ws = wb["Test Cases"]

    if "Generated Checks" not in wb.sheetnames:
        gen_ws = wb.create_sheet("Generated Checks")
        _write_header(gen_ws, TEST_CASES_COLUMNS)
    generated_ws = wb["Generated Checks"]

    if "Bug Tracking" not in wb.sheetnames:
        wb.create_sheet("Bug Tracking")

    if "Dashboard" not in wb.sheetnames:
        dash = wb.create_sheet("Dashboard", 0)
        _init_dashboard_sheet(dash)

    test_case_rows, generated_checks_rows = plan_rows(results, summary_threshold)
    _write_rows(test_cases_ws, test_case_rows)
    _write_rows(generated_ws, generated_checks_rows)

    # Dashboard/Bug Tracking/Commitments Coverage are engine-owned content --
    # only auto-populated on the engine's own default template. A project
    # supplying its own custom .xlsx template is trusted to own those sheets
    # itself (this is the same rule the Bug Tracking sheet has always
    # followed; see test_build_report_from_template_preserves_untouched_sheets).
    if using_default_template:
        _populate_dashboard(wb["Dashboard"], results, failure_categories)

        bug_rows, bug_id_by_test_id = build_bug_rows(results, failure_categories)
        bug_ws = wb["Bug Tracking"]
        _write_header(bug_ws, BUG_TRACKING_COLUMNS)
        _write_simple_rows(bug_ws, bug_rows, BUG_TRACKING_COLUMNS)

        if "Commitments Coverage" not in wb.sheetnames:
            wb.create_sheet("Commitments Coverage")
        commitments_ws = wb["Commitments Coverage"]
        _write_header(commitments_ws, COMMITMENTS_COLUMNS)
        commitments_rows = build_commitments_rows(commitments or [], results, bug_id_by_test_id)
        _write_simple_rows(commitments_ws, commitments_rows, COMMITMENTS_COLUMNS)
        if not commitments_rows:
            note = commitments_ws.cell(row=2, column=1, value="No commitments declared for this project (add commitments.yaml).")
            note.font = Font(italic=True, color="595959")

    return wb


def write_report(
    results_path: Path,
    out_path: Path,
    summary_threshold: int = 10,
    template_path: Optional[Path] = None,
    failure_categories: Optional[dict[str, dict[str, str]]] = None,
    commitments: Optional[list[dict[str, Any]]] = None,
) -> Path:
    data = json.loads(Path(results_path).read_text(encoding="utf-8"))
    wb = build_report(
        data["results"],
        summary_threshold=summary_threshold,
        template_path=template_path,
        failure_categories=failure_categories,
        commitments=commitments,
    )
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return out_path
