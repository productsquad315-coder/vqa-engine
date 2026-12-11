"""Integration proof for the `covered` coverage-confidence gap fix.

Context: `coverage_confidence.classify_operation()`'s "covered" state
requires execution evidence that `plan.coverage.build_operation_coverage()`
never produced from a real pipeline run -- only hand-crafted unit-test rows
carried a "completed"/"status_counts" key, which masked the gap. This test
runs a REAL `qa run` against a live fake server, loads the REAL results.json
it writes, and proves that feeding those results into
`build_operation_coverage(..., results=...)` now lets
`coverage_confidence.classify_operation()` reach "covered" for an operation
that actually executed and passed -- not a fixture standing in for one.
"""

from __future__ import annotations

import json

from vqa.cli import main
from vqa.config import load_qa_project
from vqa.coverage_confidence import classify_operation
from vqa.orchestrate import qa_run, qa_run_full
from vqa.plan import build_operation_coverage, build_plan
from vqa.reporting.results_stream import iter_results_rows
from vqa.run_bundle import verify_run_manifest


def test_real_run_results_make_an_operation_covered(widget_project, live_server):
    exit_code, plan_path, results_path = qa_run(widget_project, environment="local", pytest_args=["-k", "happy"])
    assert exit_code == 0

    results = list(iter_results_rows(results_path))
    assert any(row["status"] == "Pass" for row in results), "expected at least one real passing result to build on"

    project = load_qa_project(widget_project)
    plan = build_plan(project, "local")
    rows = build_operation_coverage(
        plan, project.contract, project.qa_config.coverage_exceptions, results=results,
    )
    classifications = {row.operation_id: classify_operation(row) for row in rows}

    covered = {op_id: c for op_id, c in classifications.items() if c.confidence == "covered"}
    assert covered, (
        "expected at least one operation classified 'covered' from real run evidence; got "
        f"{[c.confidence for c in classifications.values()]}"
    )
    assert "createWidget" in covered
    assert "completed check(s) provide execution evidence" in covered["createWidget"].reason


def test_plan_only_call_without_results_never_reports_covered(widget_project, live_server):
    """Unchanged pre-existing behavior: no `results` means no execution
    evidence, so onboarding-/plan-time callers still see at most
    safely_testable/blocked/unknown -- never a fabricated 'covered'."""
    project = load_qa_project(widget_project)
    plan = build_plan(project, "local")
    rows = build_operation_coverage(plan, project.contract, project.qa_config.coverage_exceptions)

    classifications = [classify_operation(row) for row in rows]
    assert all(c.confidence != "covered" for c in classifications)


def test_qa_run_full_writes_a_coverage_confidence_artifact_with_covered_operations(widget_project, live_server):
    """The remaining real gap: `qa run`'s own pipeline (orchestrate.qa_run_full)
    must turn its own execution evidence into the same coverage-confidence
    artifact `qa coverage-confidence` produces standalone, written into the
    run folder and included in the tamper-evident run-manifest."""
    result = qa_run_full(widget_project, environment="local")
    assert result.exit_code == 0 or result.exit_code == 1  # some negative checks may fail; that's fine

    coverage_confidence_path = result.run_dir / "coverage-confidence.json"
    assert coverage_confidence_path.is_file()
    payload = json.loads(coverage_confidence_path.read_text(encoding="utf-8"))
    assert payload["counts"]["covered"] > 0
    covered_ids = {op["operation_id"] for op in payload["operations"] if op["confidence"] == "covered"}
    assert "createWidget" in covered_ids

    # It must be a real, hashed member of the run bundle, not a stray file.
    verification = verify_run_manifest(result.run_dir)
    assert verification.valid, verification.messages


def test_cli_coverage_confidence_command_picks_up_the_latest_real_run(widget_project, live_server, capsys):
    """`qa coverage-confidence <project>` run after a real `qa run` must find
    that run's results.json on its own and report `covered`, not just
    plan-time states -- proving the CLI wiring (not only the library
    function) reaches the fix."""
    qa_run_full(widget_project, environment="local")
    capsys.readouterr()  # discard the run's own stdout

    exit_code = main(["coverage-confidence", str(widget_project)])
    assert exit_code == 0

    out = capsys.readouterr().out
    assert "covered=" in out
    assert "covered=0" not in out

    payload = json.loads((widget_project / "coverage-confidence.json").read_text(encoding="utf-8"))
    assert payload["counts"]["covered"] > 0
