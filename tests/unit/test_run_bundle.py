"""The portable run bundle is self-verifying after it is copied elsewhere."""

from types import SimpleNamespace

import vqa.cli as cli_mod
from vqa.run_bundle import MANIFEST_FILE_NAME, verify_run_manifest, write_run_manifest


def test_run_manifest_verifies_and_detects_a_modified_artifact(tmp_path):
    plan = tmp_path / "plan.json"
    results = tmp_path / "results.json"
    report = tmp_path / "report.xlsx"
    plan.write_text('{"tests": []}\n', encoding="utf-8")
    results.write_text('{"results": []}\n', encoding="utf-8")
    report.write_bytes(b"spreadsheet evidence")

    manifest = write_run_manifest(
        tmp_path,
        environment="local",
        counts={"Pass": 2},
        artifacts={"plan": plan, "results": results, "report": report},
    )

    assert manifest.name == MANIFEST_FILE_NAME
    assert verify_run_manifest(tmp_path).valid

    results.write_text('{"results": ["modified"]}\n', encoding="utf-8")
    checked = verify_run_manifest(tmp_path)
    assert not checked.valid
    assert checked.messages == ["results.json: byte size differs for results.json"]


def test_run_manifest_detects_an_unexpected_added_file(tmp_path):
    evidence = tmp_path / "results.json"
    evidence.write_text('{"results": []}\n', encoding="utf-8")
    write_run_manifest(tmp_path, environment="local", counts={}, artifacts={"results": evidence})
    (tmp_path / "injected.txt").write_text("not declared", encoding="utf-8")

    checked = verify_run_manifest(tmp_path)
    assert not checked.valid
    assert checked.messages == ["unexpected artifact: injected.txt"]


def test_run_manifest_ignores_an_excel_temporary_lock_file(tmp_path):
    report = tmp_path / "report.xlsx"
    report.write_bytes(b"spreadsheet evidence")
    write_run_manifest(tmp_path, environment="local", counts={}, artifacts={"report": report})
    (tmp_path / "~$report.xlsx").write_bytes(b"office lock")

    assert verify_run_manifest(tmp_path).valid


def test_run_manifest_rejects_paths_outside_the_run_directory(tmp_path):
    outside = tmp_path.parent / "outside.json"
    outside.write_text("not bundle evidence", encoding="utf-8")

    try:
        write_run_manifest(tmp_path, environment="local", counts={}, artifacts={"outside": outside})
    except ValueError as exc:
        assert "not directly inside" in str(exc)
    else:
        raise AssertionError("outside evidence should not enter a run manifest")


def test_verify_run_command_reports_a_valid_bundle(tmp_path, capsys):
    evidence = tmp_path / "results.json"
    evidence.write_text('{"results": []}\n', encoding="utf-8")
    write_run_manifest(tmp_path, environment="local", counts={}, artifacts={"results": evidence})

    assert cli_mod._cmd_verify_run(SimpleNamespace(run_dir=str(tmp_path))) == 0
    assert "OK: all declared run artifacts match" in capsys.readouterr().out
