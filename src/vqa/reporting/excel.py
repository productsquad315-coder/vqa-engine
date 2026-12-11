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
import os
import re
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.styles.cell_style import StyleArray
from openpyxl.worksheet.worksheet import Worksheet

from ..findings import Finding, consolidate_findings
from ..findings import _CONFIDENCE_ORDER, _describe
from .results_stream import cap_warnings, load_results_rows, sanitize_result_rows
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
    # Appended last so every existing column keeps its position.
    ("Finding ID", 22),
]
TEST_CASES_COLUMN_NAMES = [name for name, _ in TEST_CASES_COLUMNS]

FINDINGS_COLUMNS: list[tuple[str, int]] = [
    ("Finding ID", 22),
    ("Title", 50),
    ("Confidence", 16),
    ("Category", 20),
    ("Endpoint", 30),
    ("Occurrences", 12),
    ("Impact", 50),
    ("Owner", 18),
    ("Reproduction", 60),
    ("Linked Test IDs", 50),
]
FINDINGS_COLUMN_NAMES = [name for name, _ in FINDINGS_COLUMNS]
_FINDING_LINKED_IDS_LIMIT = 40
_FINDING_CONFIDENCE_ORDER = ("confirmed", "probable", "needs review", "test/config issue")

BUG_TRACKING_COLUMNS: list[tuple[str, int]] = [
    ("Bug ID", 14),
    ("Module", 16),
    ("Summary", 46),
    ("Confidence", 16),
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
# Observed causes recorded by the runner (results.json `cause`) that describe
# a defect in the API under test. They get Bug Tracking rows and count toward
# "Top issues" just like the heuristic `application defect` bucket does.
# `needs review` is included on purpose: a failure nobody could attribute
# must stay visible as a finding, never vanish from the bug list.
_BUG_CATEGORIES = frozenset({APPLICATION_DEFECT, "API behavior", "contract mismatch", "needs review"})
# Characters XML 1.0 (and therefore .xlsx) cannot store; openpyxl raises
# IllegalCharacterError on them, which would abort the whole report.
_ILLEGAL_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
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

_WRAP_TOP_LEFT = Alignment(wrap_text=True, vertical="top", horizontal="left")
_CENTER = Alignment(horizontal="center", vertical="center")
_STRIPE_FILL = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
_STYLE_COLLECTION = {
    "alignment": ("_alignments", "alignmentId"),
    "border": ("_borders", "borderId"),
    "font": ("_fonts", "fontId"),
    "fill": ("_fills", "fillId"),
}


class _StyleIds:
    """Applies shared style objects to cells without re-hashing them per cell.

    `cell.font = x` serialises and hashes `x` to find its slot in the
    workbook's style table, which dominated report time (>60% at 10k rows).
    The slot for a given constant never changes, so look it up once and write
    the id straight into the cell's style array -- exactly what the descriptor
    does, in the same first-use order, so the styles.xml is unchanged.
    Only pass module-level constants: the memo is keyed by object identity."""

    def __init__(self, ws: Worksheet) -> None:
        self._workbook = ws.parent
        self._memo: dict[tuple[str, int], int] = {}

    def apply(self, cell, **styles: Any) -> None:
        if not cell._style:
            cell._style = StyleArray()
        for name, style in styles.items():
            key = (name, id(style))
            style_id = self._memo.get(key)
            if style_id is None:
                collection, _ = _STYLE_COLLECTION[name]
                style_id = getattr(self._workbook, collection).add(style)
                self._memo[key] = style_id
            setattr(cell._style, _STYLE_COLLECTION[name][1], style_id)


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

    findings_ws = wb.create_sheet("Findings")
    _write_header(findings_ws, FINDINGS_COLUMNS)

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
    label_cell = _set_cell(ws, row, 1, label)
    label_cell.font = Font(bold=True, size=11)
    label_cell.alignment = Alignment(vertical="top")
    value_cell = _set_cell(ws, row, 2, value)
    value_cell.font = Font(size=11, bold=bold_value)
    value_cell.alignment = Alignment(vertical="top", wrap_text=True, horizontal="left")
    return row + 1


def _section_row(ws: Worksheet, row: int, text: str) -> int:
    cell = _set_cell(ws, row, 1, text.upper())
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
    partial_note: Optional[str] = None,
    findings: Optional[list[Finding]] = None,
    data_warnings: Optional[list[str]] = None,
) -> int:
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
    blocked_by_category: dict[str, list[str]] = {}
    for r in blocked_results:
        blocked_groups.setdefault(blocked_root_cause(r), []).append(r["test_id"])
        category = (r.get("metadata") or {}).get("blocked_category") or "needs_decision"
        blocked_by_category.setdefault(category, []).append(r["test_id"])

    row = 3
    if partial_note:
        # A pass rate over a hand-picked subset must never read as a verdict
        # on the whole contract.
        row = _section_row(ws, row, "PARTIAL RUN - not the full plan")
        row = _kv_row(ws, row, "Scope", partial_note)
        row += 1
    if findings is not None:
        # Findings lead; the raw test counts below are the evidence behind them.
        row = _section_row(ws, row, "Findings by confidence (see Findings sheet)")
        row = _kv_row(ws, row, "Total findings", len(findings), bold_value=True)
        for confidence in _FINDING_CONFIDENCE_ORDER:
            members = [f for f in findings if f.confidence == confidence]
            if members:
                tests = sum(f.occurrence_count for f in members)
                row = _kv_row(ws, row, confidence, f"{len(members)} finding(s) from {tests} test(s)")
        row += 1
    row = _section_row(ws, row, "Test execution summary (raw tests)")
    row = _kv_row(ws, row, "Total test cases", total, bold_value=True)
    row = _kv_row(ws, row, "Passed", passed)
    row = _kv_row(ws, row, "Failed", failed)
    row = _kv_row(ws, row, "Blocked", blocked)
    row = _kv_row(ws, row, "Not Executed", not_executed)
    if engine_errors:
        row = _kv_row(ws, row, "Engine Errors (bug in the QA engine itself, not the API)", engine_errors)
    pass_rate = f"{(passed / total * 100):.1f}%" if total else "n/a"
    row = _kv_row(ws, row, "Pass rate", pass_rate, bold_value=True)
    attempted = passed + failed
    if blocked and attempted:
        # A raw pass rate over the whole plan reads as "the API is mostly
        # broken" when most of the gap is tests this run deliberately never
        # sent (read-only mode, a cost-sensitive exclusion, an unreviewed
        # write). This second line answers "of what we actually attempted."
        row = _kv_row(ws, row, "Pass rate of tests actually attempted", f"{(passed / attempted * 100):.1f}%")

    row += 1
    row = _section_row(ws, row, "Failures by root cause")
    if not fail_results:
        row = _kv_row(ws, row, "(none)", "")
    else:
        row = _kv_row(ws, row, f"{AUTH_CREDENTIAL} (caller's own credentials/token)", len(categories.get(AUTH_CREDENTIAL, [])))
        row = _kv_row(ws, row, f"{ENVIRONMENT_CONFIG} (service misconfigured, not the request)", len(categories.get(ENVIRONMENT_CONFIG, [])))
        row = _kv_row(ws, row, f"{APPLICATION_DEFECT} (see Bug Tracking sheet)", len(categories.get(APPLICATION_DEFECT, [])))
        # The runner records an observed cause on every result ("API behavior",
        # "contract mismatch", "test data", ...). Each needs its own line or
        # the breakdown stops adding up to the Failed count.
        for category in sorted(set(categories) - {AUTH_CREDENTIAL, ENVIRONMENT_CONFIG, APPLICATION_DEFECT}):
            note = " (see Bug Tracking sheet)" if category in _BUG_CATEGORIES else ""
            row = _kv_row(ws, row, f"{category}{note}", len(categories[category]))

    row += 1
    row = _section_row(ws, row, "Blocked, grouped by category")
    if not blocked_by_category:
        row = _kv_row(ws, row, "(none)", "")
    else:
        category_labels = {
            "quick_fix": "Quick fix (add a literal value in cases/*.yaml)",
            "needs_decision": "Needs a decision (write with no reviewed cleanup policy)",
            "policy_excluded": "Policy-excluded (read-only mode, cost-sensitive, strict profile)",
        }
        for category in ("quick_fix", "needs_decision", "policy_excluded"):
            test_ids = blocked_by_category.get(category)
            if test_ids:
                row = _kv_row(ws, row, category_labels[category], len(test_ids))
        # Any category this run didn't anticipate still gets counted, never dropped.
        for category, test_ids in blocked_by_category.items():
            if category not in category_labels:
                row = _kv_row(ws, row, category, len(test_ids))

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
    app_defects = [r for category, members in categories.items() if category in _BUG_CATEGORIES for r in members]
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

    if data_warnings:
        # Only present when a results row had to be repaired or skipped, so a
        # clean run's Dashboard is unchanged.
        row += 1
        row = _section_row(ws, row, "Data quality warnings (results.json)")
        for warning in cap_warnings(data_warnings):
            row = _kv_row(ws, row, "Warning", warning)
    return row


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


def _sanitize_cell(value: Any) -> Any:
    """Make any string safe to store in a worksheet cell: drop characters the
    file format cannot hold and enforce Excel's 32767-char cell limit. Applied
    at the single point where values are written, so a hostile or merely odd
    response body (ANSI escapes, NULs, a giant error) cannot abort the report."""
    if not isinstance(value, str):
        return value
    value = _ILLEGAL_XML_CHARS.sub("", value)
    if len(value) > EXCEL_CELL_CHAR_LIMIT:
        value = _truncate_for_excel(value)
    return value


def _set_cell(ws: Worksheet, row: int, column: int, value: Any):
    """ws.cell(...) with sanitised text that is always stored as text.

    openpyxl turns any string starting with "=" into a live formula, and API
    response text, test names and commitments are attacker/author controlled:
    "=HYPERLINK(...)" must show up as the literal text it is."""
    value = _sanitize_cell(value)
    cell = ws.cell(row=row, column=column, value=value)
    if isinstance(value, str) and value.startswith("="):
        cell.data_type = "s"
        cell.quotePrefix = True
    return cell


def _truncate_for_excel(text: str) -> str:
    if len(text) <= EXCEL_CELL_CHAR_LIMIT:
        return text
    # The marker names how much was dropped; its own length (<= 80 chars) is
    # reserved up front so the result never exceeds the limit.
    keep = EXCEL_CELL_CHAR_LIMIT - 80
    return text[:keep] + f"\n...[truncated {len(text) - keep} chars; see results.json]"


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
        cell.hyperlink = _ILLEGAL_XML_CHARS.sub("", matches[-1])


# rule -> (scenario, description label, expected result). The G14-G21
# checks run in dedicated runner branches; without an entry here their rows
# would show a bare rule code and an empty description.
_OPT_IN_RULE_COPY = {
    "G14": ("Lifecycle: a {resource} can be created, read back, deleted, and is then no longer readable",
            "opt-in resource lifecycle", "create, read, delete succeed; the deleted resource is not found"),
    "G15": ("Pagination: {op} pages are stable, non-overlapping and complete",
            "opt-in pagination invariants", "no item repeats or goes missing across pages"),
    "G16": ("Async job: {op} starts a job that reaches a success status when polled",
            "opt-in async job polling", "job reaches a configured success status before polling gives up"),
    "G17": ("Rate limit: {op} honours its Retry-After header and succeeds when retried",
            "opt-in rate-limit retry", "a rate-limited response carries Retry-After and the retry succeeds"),
    "G18": ("Collection invariants: {op} returns unique items matching the configured filter and sort order",
            "opt-in collection invariants", "unique ids, filter respected, sort order held"),
    "G19": ("Transition: {resource} accepts the allowed state change and rejects the forbidden one",
            "opt-in state transition", "allowed step succeeds; forbidden step is rejected"),
    "G20": ("Method enforcement: {op} rejects an undeclared {method} request (expects HTTP {expected_status})",
            "opt-in method enforcement", "HTTP {expected_status}"),
    "G21": ("OpenAPI link: following the {link} link from {op} reaches the linked operation",
            "OpenAPI response link workflow", "each linked call returns its documented success status"),
}


class _Fields(dict):
    def __missing__(self, key):
        return "?"


def _copy_fields(result: dict[str, Any]) -> dict[str, Any]:
    metadata = result.get("metadata") or {}
    expected = result.get("expected_status")
    return _Fields(
        op=result.get("operation_id") or result.get("test_id") or "?",
        resource=metadata.get("resource_name") or str(result.get("test_id", "?")).split(".")[0],
        method=(metadata.get("method_enforcement") or {}).get("method", "?"),
        expected_status=expected if expected is not None else "the configured status",
        link=metadata.get("openapi_link", "?"),
    )


def format_test_data(result: dict[str, Any]) -> str:
    request = result.get("request") or {}
    endpoint = (result.get("metadata") or {}).get("endpoint", "")  # e.g. "POST /api/v1/codes"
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
    if rule in _OPT_IN_RULE_COPY:
        return _OPT_IN_RULE_COPY[rule][0].format_map(_copy_fields(result))
    if rule == "declared_case":
        return metadata.get("case_name", result["test_id"])
    if rule == "EXT":
        if metadata.get("external_format") == "playwright" or metadata.get("framework") in {
            "playwright", "selenium", "cypress", "puppeteer"
        }:
            project = f" [{metadata['project']}]" if metadata.get("project") else ""
            flaky = " [flaky]" if metadata.get("flaky") else ""
            return (
                f"{metadata.get('tool', 'Playwright')}{project}: "
                f"{metadata.get('case_name', result['test_id'])}{flaky}"
            )
        if metadata.get("external_format") == "sarif":
            return (
                f"{metadata.get('scanner', metadata.get('tool', 'Security scanner'))}: "
                f"{metadata.get('case_name', result['test_id'])} "
                f"[{metadata.get('severity', 'unknown')}]"
            )
        if metadata.get("external_format") == "k6":
            return f"{metadata.get('tool', 'k6')}: {metadata.get('case_name', result['test_id'])}"
        return f"{metadata.get('tool', 'External tool')}: {metadata.get('case_name', result['test_id'])}"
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
    if rule in _OPT_IN_RULE_COPY:
        return f"Rule: {rule} ({_OPT_IN_RULE_COPY[rule][1]}) | Operation: {result.get('operation_id') or result['test_id']}"
    if rule == "declared_case":
        kind = metadata.get("kind", "single")
        if kind == "workflow":
            steps = metadata.get("workflow_steps") or []
            return f"Declared case (workflow, {len(steps)} steps) | Operation chain: " + " -> ".join(
                s.get("operation", "?") for s in steps
            )
        return f"Declared case (single call) | Operation: {result['operation_id']}"
    if rule == "EXT":
        if metadata.get("external_format") == "playwright":
            location = metadata.get("location") or {}
            where = location.get("file", "unknown location")
            if location.get("line") is not None:
                where += f":{location['line']}"
            attachments = metadata.get("attachments") or []
            return (
                f"Playwright Test JSON | Project: {metadata.get('project', 'default')} | "
                f"Location: {where} | Attempts: {metadata.get('attempt_count', 0)} | "
                f"Final status: {metadata.get('playwright_status', '?')} | "
                f"Attachments retained: {sum(1 for item in attachments if item.get('path'))}"
            )
        if metadata.get("framework") in {"playwright", "selenium", "cypress", "puppeteer"}:
            suite = metadata.get("suite") or metadata.get("classname") or "external suite"
            return (
                f"{str(metadata.get('framework', 'browser')).title()} "
                f"{metadata.get('language') or 'suite'} via JUnit | "
                f"Suite: {suite}"
            )
        if metadata.get("external_format") == "sarif":
            location = metadata.get("location") or {}
            where = location.get("uri", "unknown location")
            if location.get("start_line") is not None:
                where += f":{location['start_line']}"
            help_text = f" | Help: {metadata['help_uri']}" if metadata.get("help_uri") else ""
            suppressed = " | Suppressed" if metadata.get("suppressed") else ""
            return (
                f"External SARIF finding | Rule: {metadata.get('rule_id', '?')} | "
                f"Location: {where} | Fingerprint: {metadata.get('fingerprint', '?')}"
                f"{suppressed}{help_text}"
            )
        if metadata.get("external_format") == "k6":
            if metadata.get("threshold") is None:
                return (
                    f"External k6 performance summary | Metrics: {metadata.get('metric_count', 0)} | "
                    f"Duration: {metadata.get('duration_ms', '?')} ms"
                )
            values = json.dumps(metadata.get("values") or {}, sort_keys=True, ensure_ascii=False)
            return (
                f"External k6 threshold | Metric: {metadata.get('metric', '?')} "
                f"({metadata.get('metric_type', '?')}/{metadata.get('contains', '?')}) | "
                f"Values: {values} | Duration: {metadata.get('duration_ms', '?')} ms"
            )
        suite = metadata.get("suite") or metadata.get("classname") or "external suite"
        return f"External JUnit integration: {metadata.get('tool', '?')} | Suite: {suite}"
    return ""


def _expected_result(result: dict[str, Any]) -> str:
    metadata = result.get("metadata") or {}
    if result["rule"] in _OPT_IN_RULE_COPY and not metadata.get("expect"):
        return _OPT_IN_RULE_COPY[result["rule"]][2].format_map(_copy_fields(result))
    if result["rule"] == "EXT":
        if metadata.get("external_format") == "playwright" or metadata.get("framework") in {
            "playwright", "selenium", "cypress", "puppeteer"
        }:
            framework_name = metadata.get("framework") or (
                "playwright" if metadata.get("external_format") == "playwright" else "browser"
            )
            framework = str(framework_name).title()
            return f"{framework} browser test reaches its configured expected status"
        if metadata.get("external_format") == "sarif":
            return "No unsuppressed finding at or above the configured SARIF severity threshold"
        if metadata.get("external_format") == "k6":
            threshold = metadata.get("threshold")
            return f"k6 threshold passes: {threshold}" if threshold else "k6 summary is produced"
        return "External tool check passes"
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


def result_to_row(
    result: dict[str, Any], finding_id_by_test: Optional[Mapping[str, str]] = None
) -> dict[str, str]:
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
        "Finding ID": (finding_id_by_test or {}).get(result["test_id"], ""),
    }


def _group_key(result: dict[str, Any]) -> Optional[tuple[str, str]]:
    if result["rule"] in _GROUPABLE_RULES:
        return (result["operation_id"], result["rule"])
    return None


def _group_label(rule: str) -> str:
    return {"G2": "Boundary checks", "G3": "Missing required fields", "G6": "Invalid value checks"}[rule]


def plan_rows(
    results: list[dict[str, Any]],
    summary_threshold: int,
    finding_id_by_test: Optional[Mapping[str, str]] = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Returns (test_cases_rows, generated_checks_rows), in results order,
    with G2/G3 groups summarized where the locked rule allows it."""
    test_case_rows: list[dict[str, str]] = []
    generated_checks_rows: list[dict[str, str]] = []
    for sheet, row in iter_plan_rows(results, summary_threshold, finding_id_by_test):
        (test_case_rows if sheet == _SHEET_TEST_CASES else generated_checks_rows).append(row)
    return test_case_rows, generated_checks_rows


_SHEET_TEST_CASES = "Test Cases"
_SHEET_GENERATED = "Generated Checks"


def iter_plan_rows(
    results: list[dict[str, Any]],
    summary_threshold: int,
    finding_id_by_test: Optional[Mapping[str, str]] = None,
    consume: bool = False,
):
    """Yields (sheet name, row) in the exact order `plan_rows` lists them.

    A generator so a 100k-row report never holds the formatted text of every
    row twice (once as row dicts, once as worksheet cells).  With `consume`
    the caller gives up `results` (it is emptied) and each raw result is
    released as soon as its row has been produced."""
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

    if consume:
        results.clear()
    for position, item in enumerate(order):
        order[position] = None
        if isinstance(item, tuple):
            group = groups.pop(item) if consume else groups[item]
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
                yield _SHEET_TEST_CASES, summary
                for r in group:
                    yield _SHEET_GENERATED, result_to_row(r, finding_id_by_test)
            else:
                for r in group:
                    yield _SHEET_TEST_CASES, result_to_row(r, finding_id_by_test)
        else:
            yield _SHEET_TEST_CASES, result_to_row(item, finding_id_by_test)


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


class _TestCaseSheetWriter:
    """Appends Test Cases / Generated Checks rows one at a time (row 2 down)."""

    def __init__(self, ws: Worksheet) -> None:
        self.ws = ws
        self.next_row = 2
        self._styles = _StyleIds(ws)
        self._column_widths = {name: width for name, width in TEST_CASES_COLUMNS}
        self._status_col = TEST_CASES_COLUMN_NAMES.index("Status") + 1

    def write(self, row: dict[str, str]) -> None:
        ws, styles, row_idx = self.ws, self._styles, self.next_row
        self.next_row += 1
        for col_idx, column_name in enumerate(TEST_CASES_COLUMN_NAMES, start=1):
            value = row.get(column_name, "")
            cell = _set_cell(ws, row_idx, col_idx, value)
            styles.apply(
                cell,
                alignment=_WRAP_TOP_LEFT,
                border=_THIN_BORDER,
                font=_MONOSPACE_FONT if column_name in _MONOSPACE_COLUMNS else _DEFAULT_FONT,
            )
            if column_name == "Actual Result":
                _link_screenshot(cell, value)

        status = row.get("Status")
        status_cell = ws.cell(row=row_idx, column=self._status_col)
        fill = _STATUS_FILL.get(status)
        if fill is not None:
            styles.apply(status_cell, fill=fill, font=_STATUS_FONT.get(status, _DEFAULT_FONT))
        styles.apply(status_cell, alignment=_CENTER)

        # Zebra striping on non-JSON columns for readability across a long sheet.
        if row_idx % 2 == 0:
            for col_idx, column_name in enumerate(TEST_CASES_COLUMN_NAMES, start=1):
                if column_name not in _MONOSPACE_COLUMNS and column_name != "Status":
                    styles.apply(ws.cell(row=row_idx, column=col_idx), fill=_STRIPE_FILL)

        ws.row_dimensions[row_idx].height = _estimate_row_height(row, self._column_widths)


def _write_rows(ws: Worksheet, rows) -> None:
    writer = _TestCaseSheetWriter(ws)
    for row in rows:
        writer.write(row)


def _confidence_rank(confidence: str) -> int:
    if confidence in _FINDING_CONFIDENCE_ORDER:
        return len(_FINDING_CONFIDENCE_ORDER) - _FINDING_CONFIDENCE_ORDER.index(confidence)
    return 0


def build_findings_rows(findings: list[Finding]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for finding in sorted(findings, key=lambda f: (-_confidence_rank(f.confidence), f.finding_id)):
        linked = list(finding.test_ids)
        linked_text = ", ".join(linked[:_FINDING_LINKED_IDS_LIMIT])
        if len(linked) > _FINDING_LINKED_IDS_LIMIT:
            linked_text += f", ... and {len(linked) - _FINDING_LINKED_IDS_LIMIT} more (see findings.json)"
        repro = finding.reproduction or {}
        reproduction = str(repro.get("curl", ""))
        if repro.get("note"):
            reproduction += "\n" + str(repro["note"])
        rows.append(
            {
                "Finding ID": finding.finding_id,
                "Title": finding.title,
                "Confidence": finding.confidence,
                "Category": finding.category,
                "Endpoint": finding.endpoint,
                "Occurrences": finding.occurrence_count,
                "Impact": finding.impact,
                "Owner": finding.recommended_owner,
                "Reproduction": reproduction,
                "Linked Test IDs": linked_text,
            }
        )
    return rows


def build_bug_rows(
    results: list[dict[str, Any]], failure_categories: Optional[dict[str, dict[str, str]]] = None
) -> tuple[list[dict[str, str]], dict[str, str]]:
    """One row per Fail result classified as `application defect` -- auth
    and environment/config failures are counted on the Dashboard but don't
    get a Bug Tracking row of their own (they're not application bugs).
    Returns (rows, {test_id: bug_id}) so callers (Commitments Coverage) can
    link a failing test back to the bug it produced."""
    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for result in results:
        category = classify_root_cause(result, failure_categories)
        if category not in _BUG_CATEGORIES:
            continue
        grouped.setdefault(_bug_group_key(result), []).append(result)

    rows: list[dict[str, str]] = []
    bug_id_by_test_id: dict[str, str] = {}
    n = 0
    for group in grouped.values():
        result = group[0]
        category = classify_root_cause(result, failure_categories) or APPLICATION_DEFECT
        n += 1
        bug_id = f"BUG-{n:03d}"
        for member in group:
            bug_id_by_test_id[member["test_id"]] = bug_id
        metadata = result.get("metadata") or {}
        response = result.get("response") or {}
        profiles = [
            (member.get("metadata") or {}).get("device")
            for member in group
            if (member.get("metadata") or {}).get("device")
        ]
        note = result.get("error") or f"HTTP {response.get('status', '?')}"
        if profiles:
            note += "\nAffected profiles: " + ", ".join(dict.fromkeys(profiles))
        # Same confidence vocabulary and derivation as the Findings sheet
        # (`Finding.confidence`, via `_describe`) -- a bug grouping several
        # results takes the weakest (least certain) confidence among them,
        # mirroring how `_build_finding` consolidates confidence.
        confidence = min(
            (_describe(member).confidence for member in group),
            key=lambda value: _CONFIDENCE_ORDER.get(value, 0),
        )
        rows.append(
            {
                "Bug ID": bug_id,
                "Module": metadata.get("module", ""),
                "Summary": _test_scenario(result),
                "Confidence": confidence,
                "Repro Steps": format_test_data(result),
                "Expected": _expected_result(result),
                "Actual": format_actual_result(result),
                "Severity": default_severity(result, category),
                "Priority": default_priority(result, category),
                "Status": "Open",
                "Environment": metadata.get("endpoint", ""),
                "Test Case ID": ", ".join(member["test_id"] for member in group),
                "Root Cause / Notes": note,
            }
        )
    return rows, bug_id_by_test_id


def _bug_group_key(result: dict[str, Any]) -> tuple[Any, ...]:
    """Group a defect for the Bug Tracking sheet.

    Declared cases remain one finding each: even matching text can arise from
    different workflows. API checks likewise stay independent because their
    endpoint/test identity is part of the evidence.
    """
    return ("test", result.get("test_id"))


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

    styles = _StyleIds(ws)
    status_idx = column_names.index(status_col) + 1 if status_col else None
    severity_idx = column_names.index(severity_col) + 1 if severity_col else None
    for row_idx, row in enumerate(rows, start=2):
        for col_idx, column_name in enumerate(column_names, start=1):
            value = row.get(column_name, "")
            cell = _set_cell(ws, row_idx, col_idx, value)
            styles.apply(cell, alignment=_WRAP_TOP_LEFT, border=_THIN_BORDER, font=_DEFAULT_FONT)
            if column_name == "Actual":
                _link_screenshot(cell, value)

        if status_col:
            status_value = row.get(status_col)
            status_cell = ws.cell(row=row_idx, column=status_idx)
            fill = _STATUS_LIKE_FILL.get(status_value)
            if fill is not None:
                styles.apply(status_cell, fill=fill, font=_STATUS_LIKE_FONT.get(status_value, _DEFAULT_FONT))
            styles.apply(status_cell, alignment=_CENTER)

        if severity_col:
            styles.apply(ws.cell(row=row_idx, column=severity_idx), alignment=_CENTER)

        if row_idx % 2 == 0:
            for col_idx, column_name in enumerate(column_names, start=1):
                if column_name not in (status_col, severity_col):
                    styles.apply(ws.cell(row=row_idx, column=col_idx), fill=_STRIPE_FILL)

        ws.row_dimensions[row_idx].height = _estimate_row_height(row, column_widths)


def build_report(
    results: list[dict[str, Any]],
    summary_threshold: int = 10,
    template_path: Optional[Path] = None,
    failure_categories: Optional[dict[str, dict[str, str]]] = None,
    commitments: Optional[list[dict[str, Any]]] = None,
    coverage_guidance: Optional[list[dict[str, str]]] = None,
    partial_note: Optional[str] = None,
    findings: Optional[list[Finding]] = None,
    data_warnings: Optional[list[str]] = None,
    _consume_results: bool = False,
) -> Workbook:
    # Row-level defects degrade to warnings; they never abort the report.
    results, row_warnings = sanitize_result_rows(results)
    data_warnings = [*(data_warnings or []), *row_warnings]
    if findings is None:
        findings = consolidate_findings(results)
    finding_id_by_test = {tid: f.finding_id for f in findings for tid in f.test_ids}
    using_default_template = template_path is None or not Path(template_path).is_file()
    wb = load_template(template_path)

    if "Test Cases" not in wb.sheetnames:
        ws = wb.create_sheet("Test Cases")
        _write_header(ws, TEST_CASES_COLUMNS)
    test_cases_ws = wb["Test Cases"]
    _ensure_finding_id_header(test_cases_ws)

    if "Generated Checks" not in wb.sheetnames:
        gen_ws = wb.create_sheet("Generated Checks")
        _write_header(gen_ws, TEST_CASES_COLUMNS)
    generated_ws = wb["Generated Checks"]
    _ensure_finding_id_header(generated_ws)

    if "Findings" not in wb.sheetnames:
        wb.create_sheet("Findings", 1 if "Dashboard" in wb.sheetnames else 0)
    findings_ws = wb["Findings"]
    _write_header(findings_ws, FINDINGS_COLUMNS)
    finding_rows = build_findings_rows(findings)
    _write_simple_rows(findings_ws, finding_rows, FINDINGS_COLUMNS)
    if not finding_rows:
        note = findings_ws.cell(row=2, column=1, value="No findings: no executed check failed.")
        note.font = Font(italic=True, color="595959")

    guidance_columns = [
        ("Operation", 28),
        ("Missing Category", 24),
        ("Why Suggested", 64),
        ("Configuration Starting Point", 72),
    ]
    if "Coverage Guidance" not in wb.sheetnames:
        wb.create_sheet("Coverage Guidance")
    guidance_ws = wb["Coverage Guidance"]
    _write_header(guidance_ws, guidance_columns)
    guidance_rows = [
        {
            "Operation": item["operation_id"],
            "Missing Category": item["category"],
            "Why Suggested": item["reason"],
            "Configuration Starting Point": item["suggested_config"],
        }
        for item in (coverage_guidance or [])
    ]
    _write_simple_rows(guidance_ws, guidance_rows, guidance_columns)
    if not guidance_rows:
        note = guidance_ws.cell(row=2, column=1, value="No evidence-backed coverage suggestions for this plan.")
        note.font = Font(italic=True, color="595959")

    if "Bug Tracking" not in wb.sheetnames:
        wb.create_sheet("Bug Tracking")

    if "Dashboard" not in wb.sheetnames:
        dash = wb.create_sheet("Dashboard", 0)
        _init_dashboard_sheet(dash)

    # Dashboard/Bug Tracking/Commitments Coverage are engine-owned content --
    # only auto-populated on the engine's own default template. A project
    # supplying its own custom .xlsx template is trusted to own those sheets
    # itself (this is the same rule the Bug Tracking sheet has always
    # followed; see test_build_report_from_template_preserves_untouched_sheets).
    if using_default_template:
        _populate_dashboard(wb["Dashboard"], results, failure_categories, partial_note, findings, data_warnings)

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

    # Written last, and optionally consuming `results`: everything above that
    # needs the raw results is done, so their memory can go as rows are laid out.
    writers = {_SHEET_TEST_CASES: _TestCaseSheetWriter(test_cases_ws), _SHEET_GENERATED: _TestCaseSheetWriter(generated_ws)}
    for sheet, row in iter_plan_rows(results, summary_threshold, finding_id_by_test, consume=_consume_results):
        writers[sheet].write(row)

    return wb


def _ensure_finding_id_header(ws: Worksheet) -> None:
    """A custom template predating the Finding ID column still gets the header."""
    column = len(TEST_CASES_COLUMNS)
    if ws.cell(row=1, column=1).value and ws.cell(row=1, column=column).value is None:
        cell = ws.cell(row=1, column=column, value="Finding ID")
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[cell.column_letter].width = TEST_CASES_COLUMNS[-1][1]


def _report_timestamp(timestamp: Optional[datetime]) -> Optional[datetime]:
    """An explicit timestamp wins, then SOURCE_DATE_EPOCH; None means "now"."""
    if timestamp is not None:
        return timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if epoch.isdigit():
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc)
    return None


class _FixedTimeZip(zipfile.ZipFile):
    """ZipFile whose entries all carry one fixed modification time.

    openpyxl stamps every part with the wall clock, so two builds of identical
    results differ in their zip headers even when every byte of content matches."""

    def __init__(self, *args: Any, date_time: tuple[int, ...], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._fixed_date_time = date_time

    def writestr(self, zinfo_or_arcname, data, compress_type=None, compresslevel=None):
        if not isinstance(zinfo_or_arcname, zipfile.ZipInfo):
            info = zipfile.ZipInfo(filename=zinfo_or_arcname, date_time=self._fixed_date_time)
            info.compress_type = self.compression if compress_type is None else compress_type
            info.external_attr = 0o600 << 16
            zinfo_or_arcname = info
        else:
            zinfo_or_arcname.date_time = self._fixed_date_time
        super().writestr(zinfo_or_arcname, data, compress_type, compresslevel)

    def write(self, filename, arcname=None, compress_type=None, compresslevel=None):
        # openpyxl streams each worksheet through a temp file, whose mtime and
        # mode would otherwise leak into the entry.
        source = Path(filename)
        info = zipfile.ZipInfo(filename=(arcname or source.name).replace(os.sep, "/"), date_time=self._fixed_date_time)
        info.compress_type = self.compression if compress_type is None else compress_type
        info.external_attr = 0o600 << 16
        info.file_size = source.stat().st_size
        with source.open("rb") as src, self.open(info, "w", force_zip64=info.file_size > zipfile.ZIP64_LIMIT) as dest:
            shutil.copyfileobj(src, dest, 1024 * 1024)


def save_workbook_reproducibly(wb: Workbook, path: Path, timestamp: datetime) -> None:
    """Save `wb` so identical content gives identical bytes.

    Pins the workbook's created/modified properties and every zip entry's
    time to `timestamp` (UTC), which `Workbook.save` would otherwise take from
    the clock."""
    from openpyxl.writer.excel import ExcelWriter

    stamp = timestamp.astimezone(timezone.utc)
    wb.properties.created = stamp.replace(tzinfo=None)
    wb.properties.modified = stamp.replace(tzinfo=None)
    date_time = (max(stamp.year, 1980), stamp.month, stamp.day, stamp.hour, stamp.minute, stamp.second - stamp.second % 2)
    archive = _FixedTimeZip(path, "w", zipfile.ZIP_DEFLATED, allowZip64=True, date_time=date_time)
    try:
        ExcelWriter(wb, archive).save()
    except BaseException:
        archive.close()
        raise


def write_report(
    results_path: Path,
    out_path: Path,
    summary_threshold: int = 10,
    template_path: Optional[Path] = None,
    failure_categories: Optional[dict[str, dict[str, str]]] = None,
    commitments: Optional[list[dict[str, Any]]] = None,
    coverage_guidance: Optional[list[dict[str, str]]] = None,
    partial_note: Optional[str] = None,
    findings: Optional[list[Finding]] = None,
    timestamp: Optional[datetime] = None,
) -> Path:
    """`timestamp` (or the SOURCE_DATE_EPOCH env var) makes the .xlsx
    byte-reproducible; without either, the file carries the current time as
    before."""
    rows, read_warnings = load_results_rows(results_path)
    wb = build_report(
        rows,
        summary_threshold=summary_threshold,
        template_path=template_path,
        failure_categories=failure_categories,
        commitments=commitments,
        coverage_guidance=coverage_guidance,
        partial_note=partial_note,
        findings=findings,
        data_warnings=read_warnings,
        _consume_results=True,
    )
    del rows  # the parsed rows duplicate every string now held by the workbook
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fixed = _report_timestamp(timestamp)
    if fixed is None:
        wb.save(out_path)
    else:
        save_workbook_reproducibly(wb, out_path, fixed)
    return out_path
