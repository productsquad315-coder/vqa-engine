"""A `-k` run covers part of the plan; every artifact must say so."""

import json

from vqa.cli import main
from vqa.orchestrate import qa_run_full


def test_a_filtered_run_is_marked_in_the_manifest_and_by_qa_report(widget_project, live_server, capsys):
    filtered = qa_run_full(widget_project, environment="local", pytest_args=["-k", "healthCheck"])
    manifest = json.loads((filtered.run_dir / "run-manifest.json").read_text(encoding="utf-8"))

    assert "-k healthCheck" in manifest["partial_run"]

    assert main(["report", str(widget_project)]) in (0, 1)
    assert "PARTIAL RUN" in capsys.readouterr().out


def test_a_full_run_carries_no_partial_marker(widget_project, live_server):
    full = qa_run_full(widget_project, environment="local")

    assert "partial_run" not in json.loads((full.run_dir / "run-manifest.json").read_text(encoding="utf-8"))
