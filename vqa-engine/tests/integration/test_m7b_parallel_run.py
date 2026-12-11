"""qa run --workers N (pytest-xdist): verifies a parallel run against a real
(if fake) HTTP server produces the exact same results.json as a sequential
run of the same plan -- same test count, same statuses, same order -- which
is the whole point of merging worker-partial files back by plan order."""

import json

from vqa.orchestrate import qa_run_full


def test_parallel_run_matches_sequential_run_in_count_order_and_status(widget_project, live_server):
    sequential = qa_run_full(widget_project, environment="local", when=__import__("datetime").datetime(2026, 1, 1))
    sequential_data = json.loads(sequential.results_path.read_text(encoding="utf-8"))["results"]

    live_server.reset()
    parallel = qa_run_full(
        widget_project,
        environment="local",
        workers=2,
        when=__import__("datetime").datetime(2026, 1, 1, 0, 1),
    )
    parallel_data = json.loads(parallel.results_path.read_text(encoding="utf-8"))["results"]

    assert len(parallel_data) == len(sequential_data)
    assert [r["test_id"] for r in parallel_data] == [r["test_id"] for r in sequential_data]
    assert [r["status"] for r in parallel_data] == [r["status"] for r in sequential_data]
    assert [r["rule"] for r in parallel_data] == [r["rule"] for r in sequential_data]

    # No leftover worker-partial files -- the merge step must clean up after itself.
    assert list(parallel.results_path.parent.glob("*.worker-*.json")) == []


def test_parallel_run_still_produces_a_valid_report(widget_project, live_server):
    result = qa_run_full(widget_project, environment="local", workers=2)
    assert result.report_path.is_file()
    assert sum(result.counts.values()) > 0
