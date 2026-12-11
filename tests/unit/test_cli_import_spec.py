"""The Swagger migration command never changes its source contract."""

import yaml

from vqa.cli import main


def _swagger2_text() -> str:
    return """swagger: '2.0'\ninfo: {title: Demo, version: '1'}\npaths:\n  /health:\n    get:\n      operationId: health\n      responses:\n        '200': {description: healthy}\n"""


def test_import_spec_writes_separate_openapi3_draft(tmp_path, capsys):
    source = tmp_path / "swagger.yaml"
    source.write_text(_swagger2_text(), encoding="utf-8")

    assert main(["import-spec", "swagger.yaml", "--project-dir", str(tmp_path)]) == 0

    generated = tmp_path / "swagger.openapi3.generated.yaml"
    assert source.read_text(encoding="utf-8") == _swagger2_text()
    converted = yaml.safe_load(generated.read_text(encoding="utf-8"))
    assert converted["openapi"] == "3.0.3"
    assert converted["x-vqa-source-format"] == "swagger-2.0"
    assert "Original left unchanged" in capsys.readouterr().out


def test_import_spec_updates_qa_only_when_explicit(tmp_path):
    (tmp_path / "swagger.yaml").write_text(_swagger2_text(), encoding="utf-8")
    (tmp_path / "qa.yaml").write_text("environments: {staging: {url: https://api.example.test}}\nspec: swagger.yaml\n", encoding="utf-8")

    assert main(["import-spec", "swagger.yaml", "--project-dir", str(tmp_path), "--update-qa"]) == 0

    config = yaml.safe_load((tmp_path / "qa.yaml").read_text(encoding="utf-8"))
    assert config["spec"] == "swagger.openapi3.generated.yaml"


def test_init_converts_a_local_swagger2_spec(tmp_path):
    (tmp_path / "swagger.yaml").write_text(_swagger2_text(), encoding="utf-8")

    assert main(["init", str(tmp_path), "--non-interactive", "--api-url", "https://api.example.test", "--spec", "swagger.yaml"]) == 0

    config = yaml.safe_load((tmp_path / "qa.yaml").read_text(encoding="utf-8"))
    assert config["spec"] == "swagger.openapi3.generated.yaml"
    assert (tmp_path / "swagger.openapi3.generated.yaml").is_file()


def test_import_spec_writes_a_conversion_report_and_names_blocked_operations(tmp_path, capsys):
    import json

    from vqa.cli import main

    spec = tmp_path / "swagger.json"
    spec.write_text(json.dumps({
        "swagger": "2.0", "info": {"title": "t", "version": "1"},
        "paths": {
            "/lost/{ids}": {"get": {
                "operationId": "lostOp",
                "parameters": [{"name": "ids", "in": "path", "required": True, "type": "array",
                                "items": {"type": "string"}, "collectionFormat": "multi"}],
                "responses": {"200": {"description": "ok"}},
            }},
            "/fine": {"get": {"operationId": "fineOp", "responses": {"200": {"description": "ok"}}}},
        },
    }), encoding="utf-8")
    before = spec.read_bytes()

    assert main(["import-spec", str(spec), "--project-dir", str(tmp_path)]) == 0

    out = capsys.readouterr().out
    assert "/lost/{ids}" in out and "[BLOCKING]" in out and "/fine" not in out.split("Conversion report:")[0].split("Swagger 2 conversion")[1]
    sidecar = tmp_path / "swagger.openapi3.generated.conversion-report.json"
    assert sidecar.is_file()
    assert "/lost/{ids}" in sidecar.read_text(encoding="utf-8")
    assert spec.read_bytes() == before
