"""`_cmd_coverage_confidence` wiring: it must find the latest COMPLETE run's
results.json on its own (same search `qa report` already does) and feed it
into `build_operation_coverage`, but never crash when no run exists yet or
the latest run's evidence is unusable.
"""

from __future__ import annotations

import json

from vqa.cli import _latest_complete_run_results


def _write_manifest(run_dir):
    run_dir.mkdir(parents=True)
    (run_dir / "run-manifest.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")


def test_no_runs_dir_returns_none(tmp_path):
    assert _latest_complete_run_results(tmp_path) is None


def test_runs_dir_with_no_completed_run_returns_none(tmp_path):
    # A run folder with no run-manifest.json is still in progress/interrupted.
    (tmp_path / "runs" / "2024-01-01_000000_me_local").mkdir(parents=True)
    assert _latest_complete_run_results(tmp_path) is None


def test_incomplete_marker_excludes_a_run_even_with_a_manifest(tmp_path):
    run_dir = tmp_path / "runs" / "2024-01-01_000000_me_local"
    _write_manifest(run_dir)
    (run_dir / "results.json").write_text(json.dumps({"results": []}), encoding="utf-8")
    (run_dir / "run-incomplete").write_text("interrupted\n", encoding="utf-8")
    assert _latest_complete_run_results(tmp_path) is None


def test_completed_run_without_results_json_returns_none(tmp_path):
    run_dir = tmp_path / "runs" / "2024-01-01_000000_me_local"
    _write_manifest(run_dir)
    assert _latest_complete_run_results(tmp_path) is None


def test_picks_the_most_recently_modified_completed_run(tmp_path):
    import time

    older = tmp_path / "runs" / "2024-01-01_000000_me_local"
    newer = tmp_path / "runs" / "2024-01-02_000000_me_local"
    _write_manifest(older)
    (older / "results.json").write_text(json.dumps({"results": [{"marker": "older"}]}), encoding="utf-8")
    time.sleep(0.05)  # force a strictly later directory mtime for `newer`
    _write_manifest(newer)
    (newer / "results.json").write_text(json.dumps({"results": [{"marker": "newer"}]}), encoding="utf-8")

    found = _latest_complete_run_results(tmp_path)
    assert found == newer / "results.json"
