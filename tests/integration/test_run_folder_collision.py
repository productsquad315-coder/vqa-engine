"""Two `qa run`s landing on the same run-folder name must never silently
overwrite each other's report. Found during an adversarial pass: the old
run_folder_name() had minute-only resolution and qa_run_full() created the
folder with exist_ok=True -- two runs within the same minute collided, and
the second one's results.json/report silently replaced the first one's with
no warning at all.
"""

from __future__ import annotations

from datetime import datetime

from vqa.orchestrate import qa_run_full, run_folder_name


def test_run_folder_name_has_second_resolution():
    when = datetime(2026, 1, 1, 9, 15, 0)
    assert run_folder_name("local", when, username="alex") == "2026-01-01_091500_alex_local"


def test_two_runs_at_the_exact_same_timestamp_get_different_folders(widget_project, live_server):
    when = datetime(2026, 1, 1, 9, 15, 0)

    first = qa_run_full(widget_project, environment="local", when=when)
    live_server.reset()
    second = qa_run_full(widget_project, environment="local", when=when)

    assert first.run_dir != second.run_dir
    assert first.run_dir.is_dir() and second.run_dir.is_dir()
    assert first.results_path.is_file()
    assert second.results_path.is_file()
    # Neither run's own report was clobbered by the other's.
    assert first.report_path.is_file()
    assert second.report_path.is_file()


def test_a_refused_plan_leaves_no_empty_run_folder(widget_project, monkeypatch):
    import pytest

    from vqa import orchestrate
    from vqa.plan import CoverageGapError

    def refuse(*args, **kwargs):
        raise CoverageGapError([])

    monkeypatch.setattr(orchestrate, "qa_run", refuse)
    with pytest.raises(CoverageGapError):
        qa_run_full(widget_project, environment="local")
    runs = widget_project / "runs"
    assert not runs.exists() or not any(runs.iterdir())


def test_completed_run_has_no_marker_and_interrupted_run_is_flagged(widget_project, live_server, monkeypatch):
    import pytest

    from vqa import orchestrate
    from vqa.run_bundle import INCOMPLETE_MARKER_NAME, verify_run_manifest

    done = qa_run_full(widget_project, environment="local")
    assert not (done.run_dir / INCOMPLETE_MARKER_NAME).exists()
    assert verify_run_manifest(done.run_dir).valid

    live_server.reset()

    def die(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(orchestrate, "write_report", die)
    with pytest.raises(KeyboardInterrupt):
        qa_run_full(widget_project, environment="local")
    interrupted = [p for p in (widget_project / "runs").iterdir() if p != done.run_dir]
    assert len(interrupted) == 1
    assert (interrupted[0] / INCOMPLETE_MARKER_NAME).exists()
    assert not verify_run_manifest(interrupted[0]).valid
