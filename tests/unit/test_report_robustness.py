"""Row-level defects in results.json degrade to named warnings, never an abort.

Bundle-integrity failures (digest mismatch, extra/missing files) stay hard
failures in compare/verify; those are covered in test_compare.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "helpers"))
import synthetic_results as synth  # noqa: E402

from vqa.reporting.excel import EXCEL_CELL_CHAR_LIMIT, build_report, write_report  # noqa: E402
from vqa.reporting.results_stream import sanitize_result_rows  # noqa: E402


def _warnings(path: Path) -> list[str]:
    ws = load_workbook(path)["Dashboard"]
    rows = [(a.value, b.value) for a, b in ws.iter_rows(min_col=1, max_col=2)]
    start = [i for i, (a, _) in enumerate(rows) if a and str(a).startswith("DATA QUALITY")]
    return [b for a, b in rows[start[0] + 1:] if a == "Warning"] if start else []


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_clean_results_have_no_warning_section(tmp_path):
    path = synth.write_results_file(tmp_path / "results.json", synth.generate_results(30))
    out = write_report(path, tmp_path / "r.xlsx")
    assert _warnings(out) == []


def test_a_corrupt_row_is_skipped_with_a_warning(tmp_path):
    rows = synth.generate_results(20)
    text = synth.write_results_file(tmp_path / "good.json", rows).read_text(encoding="utf-8")
    marker = '"test_id": "' + rows[7]["test_id"] + '"'
    broken = _write(tmp_path / "results.json", text.replace(marker, "@@ " + marker, 1))
    out = write_report(broken, tmp_path / "r.xlsx")
    wb = load_workbook(out)
    ids = {row[0] for row in wb["Test Cases"].iter_rows(min_row=2, values_only=True) if row[0]}
    assert len(ids) >= 18 and rows[7]["test_id"] not in ids
    assert any("invalid JSON" in w for w in _warnings(out))


def test_a_truncated_file_reports_what_was_readable(tmp_path):
    rows = synth.generate_results(40)
    text = synth.write_results_file(tmp_path / "good.json", rows).read_text(encoding="utf-8")
    cut = _write(tmp_path / "results.json", text[: len(text) // 2])
    out = write_report(cut, tmp_path / "r.xlsx")
    assert any("truncated" in w for w in _warnings(out))
    assert load_workbook(out)["Test Cases"].max_row > 2


def test_duplicate_ids_missing_fields_and_wrong_types_are_named(tmp_path):
    rows = synth.generate_results(12)
    rows.append(dict(rows[0]))  # duplicate test_id
    rows.append("not an object")
    rows.append({"status": "Fail"})  # no test_id, rule, operation_id
    rows.append({"test_id": "odd", "status": "Fail", "rule": "G1", "operation_id": "o",
                 "metadata": ["list"], "request": "text", "response": {"body": {}}})
    rows.append({"test_id": "nostatus", "rule": "G1", "operation_id": "o"})
    path = synth.write_results_file(tmp_path / "results.json", rows)
    out = write_report(path, tmp_path / "r.xlsx")
    warnings = _warnings(out)
    joined = "\n".join(warnings)
    assert "duplicate test_id" in joined
    assert "not a JSON object" in joined
    assert "test_id missing" in joined
    assert "metadata is not an object" in joined
    assert "response has no status" in joined
    assert "status missing" in joined
    wb = load_workbook(out)
    assert {"Test Cases", "Findings", "Dashboard", "Bug Tracking"} <= set(wb.sheetnames)


def test_sanitize_returns_the_same_list_when_nothing_is_wrong():
    rows = synth.generate_results(10)
    cleaned, warnings = sanitize_result_rows(rows)
    assert cleaned is rows and warnings == []


def test_giant_cell_text_is_capped_with_an_explicit_marker():
    result = {"test_id": "t", "operation_id": "o", "rule": "ui_case", "status": "Fail",
              "response": None, "error": "e" * 100_000, "metadata": {}}
    wb = build_report([result])
    texts = [c.value for row in wb["Test Cases"].iter_rows() for c in row if isinstance(c.value, str)]
    capped = [t for t in texts if "[truncated" in t]
    assert capped and all(len(t) <= EXCEL_CELL_CHAR_LIMIT for t in texts)
    assert "see results.json]" in capped[0]


def test_build_report_does_not_mutate_the_callers_rows():
    rows = synth.generate_results(15)
    before = json.dumps(rows, sort_keys=True)
    build_report(rows)
    assert json.dumps(rows, sort_keys=True) == before


def test_compare_with_a_100_row_bundle_and_missing_optional_fields(tmp_path):
    from vqa.compare import compare_runs

    rows = [{"test_id": f"t{i}", "status": "Pass"} for i in range(100)]  # no other fields at all
    older = synth.write_bundle(tmp_path / "a", rows)
    newer = synth.write_bundle(tmp_path / "b", rows)
    assert all(t.category == "stable_pass" for t in compare_runs(older, newer).transitions)


def test_compare_names_a_results_file_that_is_not_json(tmp_path):
    from vqa.compare import CompareError, compare_runs

    older = synth.write_bundle(tmp_path / "a", [{"test_id": "t", "status": "Pass"}])
    newer = synth.write_bundle(tmp_path / "b", [{"test_id": "t", "status": "Pass"}])
    (newer / "results.json").write_text("{not json", encoding="utf-8")
    # the digest check fails first: integrity failures stay hard failures
    with pytest.raises(CompareError, match="evidence digest differs"):
        compare_runs(older, newer)
