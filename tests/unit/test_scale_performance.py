"""Scale guards: time must grow roughly linearly with rows, and memory-hungry
readers must stay incremental.

Every check compares the cost at N rows with the cost at 4N rows (CPU time,
not wall clock, because the machine is shared) so an accidental O(n^2) fails
in seconds without a 100k-row fixture.  A quadratic algorithm would take 16x;
the bound is 9x, leaving room for noise and GC.  Absolute budgets are
deliberately generous.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "helpers"))
import synthetic_results as synth  # noqa: E402

RATIO_LIMIT = 9.0


def _cpu(fn, repeat: int = 2) -> float:
    best = float("inf")
    for _ in range(repeat):
        start = time.process_time()
        fn()
        best = min(best, time.process_time() - start)
    return max(best, 0.02)  # floor: sub-20ms timings are all noise


def assert_roughly_linear(small_fn, large_fn, what: str) -> None:
    small, large = _cpu(small_fn), _cpu(large_fn)
    assert large / small < RATIO_LIMIT, f"{what}: 4x input cost {large / small:.1f}x ({small:.3f}s -> {large:.3f}s)"


def _light_rows(n: int) -> list[dict]:
    statuses = ("Pass", "Pass", "Pass", "Fail", "Blocked")
    return [
        {"test_id": f"op{i % max(n // 8, 1):05d}.G1.{i:07d}", "status": statuses[i % 5], "operation_id": "o", "rule": "G1"}
        for i in range(n)
    ]


def test_findings_consolidation_scales_linearly():
    from vqa.findings import consolidate_findings, findings_to_json, findings_to_markdown

    small, large = synth.generate_results(300), synth.generate_results(1200)

    def run(rows):
        found = consolidate_findings(rows)
        findings_to_json(found)
        findings_to_markdown(found)

    assert_roughly_linear(lambda: run(small), lambda: run(large), "consolidate_findings + exports")


def test_one_huge_failure_cluster_scales_linearly():
    """All failures share one shape, so one cluster holds every row."""
    from vqa.findings import consolidate_findings

    def rows(n):
        out = []
        for i in range(n):
            out.append({
                "test_id": f"t{i:06d}", "operation_id": "op", "rule": "G1", "status": "Fail",
                "expected_status": 200, "actual_status": 500, "error": "boom 12345",
                "request": {"method": "GET", "path_template": "/x", "body": {"k": "v" * (i % 50)}},
                "response": {"status": 500, "body": {"detail": "x" * 400}},
                "metadata": {"endpoint": "GET /x"},
            })
        return out

    small, large = rows(500), rows(2000)
    assert_roughly_linear(lambda: consolidate_findings(small), lambda: consolidate_findings(large), "single cluster")
    assert len(consolidate_findings(large)) == 1


def test_excel_report_scales_linearly():
    from vqa.reporting.excel import build_report

    small, large = synth.generate_results(200), synth.generate_results(800)
    assert_roughly_linear(lambda: build_report(list(small)), lambda: build_report(list(large)), "build_report")


def test_excel_report_has_a_generous_absolute_budget():
    from vqa.reporting.excel import build_report

    rows = synth.generate_results(600)
    start = time.process_time()
    build_report(rows)
    # ~2 ms/row measured on a loaded laptop; 50x headroom for slow CI.
    assert time.process_time() - start < 60


def test_compare_scales_linearly(tmp_path):
    from vqa.compare import compare_runs

    def bundle(n, tag):
        a = synth.write_bundle(tmp_path / f"a{tag}", _light_rows(n))
        b = synth.write_bundle(tmp_path / f"b{tag}", _light_rows(n))
        return a, b

    small, large = bundle(2000, "s"), bundle(8000, "l")
    assert_roughly_linear(lambda: compare_runs(*small), lambda: compare_runs(*large), "compare_runs")


def test_operation_coverage_scales_linearly():
    from vqa.contract import ContractModel, Operation
    from vqa.plan.coverage import build_operation_coverage
    from vqa.plan.model import Plan
    from vqa.rules.model import TestDefinition as PlannedTest

    def inputs(ops):
        contract = ContractModel(spec_path="s.json", operations=tuple(
            Operation(operation_id=f"op{i}", method="GET", path=f"/r{i}", responses={"200": {}}) for i in range(ops)
        ))
        plan = Plan()
        plan.tests = [
            PlannedTest(test_id=f"op{i % ops}.G1.{i}", operation_id=f"op{i % ops}", rule="G1", request={}, expected_status=200)
            for i in range(ops * 4)
        ]
        return plan, contract

    small, large = inputs(250), inputs(1000)
    assert_roughly_linear(lambda: build_operation_coverage(*small), lambda: build_operation_coverage(*large), "operation coverage")


def test_coverage_guidance_scales_linearly():
    from vqa.contract import Operation
    from vqa.plan.coverage import find_coverage_guidance
    from vqa.plan.model import Plan

    def inputs(ops):
        operations = tuple(
            Operation(operation_id=f"op{i}", method="GET", path=f"/r{i}", responses={"200": {}, "202": {}})
            for i in range(ops)
        )
        cfg = SimpleNamespace(async_jobs=[], rate_limits=[], pagination=[], collection_invariants=[])
        project = SimpleNamespace(
            qa_config=cfg,
            contract=SimpleNamespace(operations=operations),
            resources=SimpleNamespace(transitions=[], resources={}),
        )
        return project, Plan()

    small, large = inputs(250), inputs(1000)
    assert_roughly_linear(lambda: find_coverage_guidance(*small), lambda: find_coverage_guidance(*large), "coverage guidance")
    assert len(find_coverage_guidance(*large)) == 1000  # one async_job hint per operation


def test_merge_worker_results_scales_linearly(tmp_path):
    from vqa.results.model import merge_worker_results_json

    def prepare(n, tag):
        folder = tmp_path / tag
        folder.mkdir()
        rows = _light_rows(n)
        for worker in range(4):
            synth.write_results_file(folder / f"results.worker-gw{worker}.json", rows[worker::4])
        (folder / "plan.json").write_text(json.dumps({"tests": [{"test_id": r["test_id"]} for r in rows]}))
        return folder

    def run(folder):
        # merging consumes the worker files, so give each timing its own copy
        merge_worker_results_json(folder / "results.json", folder / "plan.json")

    timings = {}
    for n, tag in ((1500, "s"), (6000, "l")):
        folder = prepare(n, tag)
        start = time.process_time()
        run(folder)
        timings[n] = max(time.process_time() - start, 0.02)
    assert timings[6000] / timings[1500] < RATIO_LIMIT


def test_results_stream_matches_json_loads_for_any_chunk_size(tmp_path):
    from vqa.reporting.results_stream import iter_results_rows

    rows = synth.generate_results(60)
    path = synth.write_results_file(tmp_path / "results.json", rows)
    for chunk in (7, 500, 65536, 1 << 22):
        assert list(iter_results_rows(path, chunk_chars=chunk)) == rows


def test_results_stream_is_incremental(tmp_path, monkeypatch):
    """The first row is available long before the whole file has been read."""
    from vqa.reporting import results_stream

    path = synth.write_results_file(tmp_path / "results.json", synth.generate_results(200))
    fills = []
    real_fill = results_stream._Reader.fill

    def counting_fill(self, at_least=0):
        fills.append(1)
        return real_fill(self, at_least)

    monkeypatch.setattr(results_stream._Reader, "fill", counting_fill)
    stream = results_stream.iter_results_rows(path, chunk_chars=20_000)
    next(stream)
    stream.close()
    assert len(fills) <= 3 < path.stat().st_size // 20_000
