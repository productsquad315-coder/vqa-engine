"""A strict run says so in the manifest and the Excel Dashboard."""

import json

from openpyxl import load_workbook

from vqa.orchestrate import qa_run_full


def test_a_strict_run_records_its_profile_in_the_manifest_and_the_dashboard(widget_project, live_server):
    result = qa_run_full(widget_project, environment="local", profile="strict")

    manifest = json.loads((result.run_dir / "run-manifest.json").read_text(encoding="utf-8"))
    assert manifest["profile"] == "strict"
    assert "strict profile" in manifest["partial_run"]

    dashboard = load_workbook(result.report_path)["Dashboard"]
    text = "\n".join(str(c.value) for row in dashboard.iter_rows() for c in row if c.value is not None)
    assert "PARTIAL RUN" in text and "strict profile" in text


def test_the_default_run_records_no_profile(widget_project, live_server):
    result = qa_run_full(widget_project, environment="local")

    assert "profile" not in json.loads((result.run_dir / "run-manifest.json").read_text(encoding="utf-8"))
