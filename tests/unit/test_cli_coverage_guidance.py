import json

import yaml

from vqa.cli import main


def test_qa_plan_prints_non_blocking_async_guidance(tmp_path, capsys):
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "Jobs", "version": "1"},
        "paths": {
            "/exports": {
                "post": {
                    "operationId": "startExport",
                    "responses": {"202": {"description": "accepted"}},
                }
            }
        },
    }
    (tmp_path / "openapi.json").write_text(json.dumps(spec), encoding="utf-8")
    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump({
            "spec": "openapi.json",
            "environments": {"local": {"url": "http://127.0.0.1:8000"}},
            "validation_error_status": 422,
        }),
        encoding="utf-8",
    )

    exit_code = main(["plan", str(tmp_path)])
    output = capsys.readouterr().out

    assert exit_code == 0
    assert "Coverage guidance:" in output
    assert "startExport [async_job]" in output
    assert "non-blocking" in output
    assert "Operation coverage:" in output
    assert "coverage details written to" in output
    coverage = json.loads((tmp_path / "coverage.json").read_text(encoding="utf-8"))
    assert coverage["operations"][0]["operation_id"] == "startExport"


def test_qa_plan_can_promote_a_guidance_category_to_a_ci_gate(tmp_path, capsys):
    spec = {
        "openapi": "3.1.0", "info": {"title": "Jobs", "version": "1"},
        "paths": {"/exports": {"post": {"operationId": "startExport", "responses": {"202": {"description": "accepted"}}}}},
    }
    (tmp_path / "openapi.json").write_text(json.dumps(spec), encoding="utf-8")
    (tmp_path / "qa.yaml").write_text(yaml.safe_dump({
        "spec": "openapi.json", "environments": {"local": {"url": "http://127.0.0.1:8000"}},
        "validation_error_status": 422, "coverage_guidance_required": ["async_job"],
    }), encoding="utf-8")

    exit_code = main(["plan", str(tmp_path)])
    output = capsys.readouterr().out

    assert exit_code == 1
    assert "required coverage-guidance" in output and "startExport [async_job]" in output
