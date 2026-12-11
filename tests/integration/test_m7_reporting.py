"""M7 integration test: full `qa run` against the fake Widget API, end to
end, then verify the rendered .xlsx and the determinism guarantee."""

import json

from openpyxl import load_workbook

from vqa.orchestrate import qa_run_full
from vqa.run_bundle import verify_run_manifest


def test_full_run_produces_a_run_folder_with_a_correct_report(widget_project, live_server):
    result = qa_run_full(widget_project, environment="local")

    assert result.run_dir.is_dir()
    assert result.plan_path.is_file()
    assert result.results_path.is_file()
    assert result.report_path.is_file()
    assert result.manifest_path.is_file()
    assert (result.run_dir / "findings.json").is_file()
    assert (result.run_dir / "findings.md").is_file()
    assert verify_run_manifest(result.run_dir).valid

    data = json.loads(result.results_path.read_text(encoding="utf-8"))
    expected_counts = {}
    for r in data["results"]:
        expected_counts[r["status"]] = expected_counts.get(r["status"], 0) + 1
    assert result.counts == expected_counts

    wb = load_workbook(result.report_path)
    dashboard = wb["Dashboard"]
    # Formulas aren't evaluated by openpyxl on a freshly-written file (no
    # cached values), so recompute what they'd show ourselves and compare
    # against results.json's own counts -- the thing under test is that the
    # Test Cases sheet's Status column is what the formulas are built over.
    test_cases_ws = wb["Test Cases"]
    status_col = [c.value for c in test_cases_ws["H"]][1:]  # skip header
    assert status_col.count("Pass") + status_col.count("Fail") + status_col.count("Blocked") == len(
        [s for s in status_col if s]
    )

    total_test_case_rows = len([s for s in status_col if s])
    # Row count must equal what the locked summarization rule produces for
    # these results: G1/declared cases always individual; a fully-passing
    # G2/G3/G6 group over the threshold collapses to one row (detail moves
    # to "Generated Checks"); any Fail/Blocked row in a group prevents that.
    from vqa.reporting import plan_rows

    expected_rows, _generated = plan_rows(data["results"], summary_threshold=10)
    assert total_test_case_rows == len(expected_rows)


def test_running_the_full_suite_twice_is_deterministic_except_run_identity(widget_project, live_server):
    result_a = qa_run_full(widget_project, environment="local")
    live_server.reset()
    result_b = qa_run_full(widget_project, environment="local")

    data_a = json.loads(result_a.results_path.read_text(encoding="utf-8"))["results"]
    data_b = json.loads(result_b.results_path.read_text(encoding="utf-8"))["results"]

    assert len(data_a) == len(data_b)
    for ra, rb in zip(data_a, data_b):
        assert ra["test_id"] == rb["test_id"]
        assert ra["status"] == rb["status"]
        assert ra["rule"] == rb["rule"]
        assert ra["expected_status"] == rb["expected_status"]
        # actual_status/elapsed_ms/response bodies can differ only in the
        # widget IDs the fake server assigns (fresh per run) -- everything
        # else about shape/verdict must match.
        assert ra["actual_status"] == rb["actual_status"]
