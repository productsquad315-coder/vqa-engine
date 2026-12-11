"""The manual-first commands must explain a finished run without folder hunting."""

import json

from vqa.cli import main
from vqa.run_bundle import write_run_manifest


def test_connect_is_a_guided_init_alias(tmp_path):
    assert main([
        "connect", str(tmp_path), "--non-interactive",
        "--api-url", "https://api.example.test", "--spec", "openapi.yaml",
    ]) == 0
    assert (tmp_path / "qa.yaml").is_file()


def test_report_explains_a_real_finding(tmp_path, capsys):
    run_dir = tmp_path / "runs" / "demo"
    run_dir.mkdir(parents=True)
    results = run_dir / "results.json"
    results.write_text(json.dumps({"results": [{
        "test_id": "widgets.invalid", "status": "Fail", "expected_status": 422,
        "actual_status": 200, "error": "expected status 422, got 200",
    }]}), encoding="utf-8")
    write_run_manifest(run_dir, environment="demo", counts={"Fail": 1}, artifacts={"results": results})

    assert main(["report", str(tmp_path)]) == 1
    output = capsys.readouterr().out
    assert "Evidence: verified" in output
    assert "Needs attention" in output
    assert "expected 422, got 200" in output
