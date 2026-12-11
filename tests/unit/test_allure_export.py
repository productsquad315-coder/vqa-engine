import json

import pytest

from vqa.allure_export import export_allure
from vqa.run_bundle import write_run_manifest


def test_export_allure_writes_standard_result_files(tmp_path):
    (tmp_path / "results.json").write_text('{"results":[{"test_id":"g1.widgets","status":"Pass","rule":"G1","elapsed_ms":4}]}\n')
    write_run_manifest(tmp_path, environment="local", counts={"Pass": 1}, artifacts={"results": tmp_path / "results.json"})
    out = tmp_path.parent / "allure-results"
    assert export_allure(tmp_path, out) == 1
    result = json.loads(next(out.glob("*-result.json")).read_text())
    assert result["status"] == "passed" and result["historyId"]


def test_export_allure_refuses_to_change_the_verified_run(tmp_path):
    (tmp_path / "results.json").write_text('{"results": []}\n')
    write_run_manifest(tmp_path, environment="local", counts={}, artifacts={"results": tmp_path / "results.json"})
    with pytest.raises(ValueError, match="outside the verified run"):
        export_allure(tmp_path, tmp_path / "allure-results")


def test_export_allure_cli_reports_an_unverified_run_cleanly(tmp_path, capsys):
    from vqa.cli import main

    assert main(["export-allure", str(tmp_path), "--out", str(tmp_path.parent / "al-out")]) == 1
    assert "BLOCKED" in capsys.readouterr().out


def _bundle(directory, test_ids):
    directory.mkdir()
    rows = ",".join(f'{{"test_id":"{t}","status":"Pass","rule":"G1","elapsed_ms":1}}' for t in test_ids)
    (directory / "results.json").write_text('{"results":[' + rows + ']}\n')
    write_run_manifest(directory, environment="local", counts={"Pass": len(test_ids)},
                       artifacts={"results": directory / "results.json"})
    return directory


def test_re_exporting_drops_results_of_tests_no_longer_in_the_run(tmp_path):
    out = tmp_path / "allure-results"
    export_allure(_bundle(tmp_path / "first", ["old.test", "kept.test"]), out)
    export_allure(_bundle(tmp_path / "second", ["kept.test"]), out)

    names = {json.loads(path.read_text())["name"] for path in out.glob("*-result.json")}
    assert names == {"kept.test"}


def test_re_exporting_leaves_other_tools_results_in_a_shared_folder_alone(tmp_path):
    out = tmp_path / "allure-results"
    out.mkdir()
    foreign = out / "other-tool-result.json"
    foreign.write_text(json.dumps({"name": "pytest-case", "labels": [{"name": "framework", "value": "pytest"}]}))

    export_allure(_bundle(tmp_path / "run", ["a.test"]), out)

    assert foreign.is_file()


def test_export_allure_rejects_an_output_path_that_is_a_file(tmp_path):
    target = tmp_path / "not-a-folder"
    target.write_text("x")
    with pytest.raises(ValueError, match="is a file"):
        export_allure(_bundle(tmp_path / "run", ["a.test"]), target)
