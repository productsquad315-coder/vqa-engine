from pathlib import Path

from vqa.cli import main

SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"
SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"


def test_qa_describe_works_directly_against_a_spec_file_no_project_needed(capsys):
    # A QA engineer exploring a brand-new spec has no qa.yaml yet -- this
    # must work with nothing but the spec itself.
    exit_code = main(["describe", str(SAMPLE_SPEC)])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "createWidget" in captured.out


def test_qa_describe_works_against_a_project_directory(capsys, monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    exit_code = main(["describe", str(SAMPLE_PROJECT), "createWidget"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "* app_id" in captured.out


def test_qa_describe_unknown_operation_reports_cleanly_not_a_crash(capsys):
    exit_code = main(["describe", str(SAMPLE_SPEC), "totallyMadeUp"])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Traceback" not in captured.out
    assert "totallyMadeUp" in captured.out


def test_qa_describe_rejects_a_directory_with_no_qayaml_and_no_spec(tmp_path, capsys):
    exit_code = main(["describe", str(tmp_path)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "qa.yaml" in captured.out
