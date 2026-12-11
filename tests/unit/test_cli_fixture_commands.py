"""`qa review-fixtures` and `qa cleanup`: previews by default, writes only on --yes."""

import json

import pytest

from vqa.cli import main

from test_fixture_review import _bytes, _project  # noqa: F401  (shared project builder)


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")


def test_review_fixtures_previews_and_never_writes(tmp_path, capsys):
    project = _project(tmp_path)
    before = _bytes(project)

    assert main(["review-fixtures", str(project)]) == 0

    out = capsys.readouterr().out
    assert "widget" in out and "POST /widgets" in out and "test-secret-value" not in out
    assert _bytes(project) == before


def test_review_fixtures_json_is_machine_readable(tmp_path, capsys):
    project = _project(tmp_path)

    assert main(["review-fixtures", str(project), "--json"]) == 0

    assert json.loads(capsys.readouterr().out)


def test_accepting_a_proposal_is_a_dry_run_until_yes(tmp_path, capsys):
    project = _project(tmp_path)
    before = _bytes(project)

    assert main(["review-fixtures", str(project), "--accept", "widget"]) == 0
    assert "Dry run" in capsys.readouterr().out
    assert _bytes(project) == before

    assert main(["review-fixtures", str(project), "--accept", "widget", "--yes"]) == 0
    assert "resources.yaml updated with: widget" in capsys.readouterr().out
    assert _bytes(project) != before


def test_accepting_an_unknown_proposal_is_refused_and_writes_nothing(tmp_path, capsys):
    project = _project(tmp_path)
    before = _bytes(project)

    assert main(["review-fixtures", str(project), "--accept", "nonexistent", "--yes"]) == 1

    assert "Nothing was written" in capsys.readouterr().out
    assert _bytes(project) == before


def test_cleanup_without_a_manifest_is_refused_with_a_sentence(tmp_path, capsys):
    project = _project(tmp_path)
    run_dir = project / "runs" / "empty-run"
    run_dir.mkdir(parents=True)

    assert main(["cleanup", str(run_dir), "--project-dir", str(project)]) == 1

    assert "REFUSED" in capsys.readouterr().out
