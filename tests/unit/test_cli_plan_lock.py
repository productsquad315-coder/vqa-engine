"""qa plan --lock, end to end through the CLI: no lockfile yet -> a hint to
create one; --lock writes plan.lock.json; a later spec change shows up as
drift on the next `qa plan`, without failing the command (informational,
unlike the Coverage Gate)."""

import json
from pathlib import Path

import pytest
import yaml

from vqa.cli import main

SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


@pytest.fixture()
def project(tmp_path):
    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump(
            {
                "spec": str(SAMPLE_SPEC),
                "environments": {"local": {"url": "http://127.0.0.1:8000"}},
                "validation_error_status": 422,
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def test_no_lockfile_yet_hints_at_creating_one(project, capsys):
    exit_code = main(["plan", str(project)])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "no plan.lock.json yet" in captured.out
    assert not (project / "plan.lock.json").is_file()


def test_lock_flag_writes_the_lockfile(project, capsys):
    exit_code = main(["plan", str(project), "--lock"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "plan.lock.json updated" in captured.out
    lock_path = project / "plan.lock.json"
    assert lock_path.is_file()
    locked = json.loads(lock_path.read_text(encoding="utf-8"))
    assert len(locked["tests"]) > 0


def test_unchanged_plan_matches_the_lock(project, capsys):
    main(["plan", str(project), "--lock"])
    capsys.readouterr()
    exit_code = main(["plan", str(project)])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "matches the locked baseline" in captured.out


def test_a_config_change_shows_up_as_drift_without_failing(project, capsys):
    main(["plan", str(project), "--lock"])
    capsys.readouterr()

    # A validation_error_status change alters every G2/G3/G6 test's expected_status.
    qa_yaml_path = project / "qa.yaml"
    config = yaml.safe_load(qa_yaml_path.read_text(encoding="utf-8"))
    config["validation_error_status"] = 400
    qa_yaml_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    exit_code = main(["plan", str(project)])
    captured = capsys.readouterr()
    assert exit_code == 0  # drift is informational, never a hard failure
    assert "differs from the locked baseline" in captured.out
    assert "changed" in captured.out


def test_a_secret_pulled_into_a_declared_case_is_not_written_to_plan_or_lock(project, monkeypatch, capsys):
    monkeypatch.setenv("CASE_TOKEN", "hunter2-token-value")
    (project / "cases").mkdir()
    (project / "cases" / "auth.yaml").write_text(
        yaml.safe_dump(
            [
                {
                    "name": "auth header",
                    "operation": "getWidget",
                    "headers": {"Authorization": "Bearer ${secret:CASE_TOKEN}"},
                    "expect": {"status": 200},
                }
            ]
        ),
        encoding="utf-8",
    )
    assert main(["plan", str(project), "--lock"]) == 0
    for name in ("plan.json", "plan.lock.json"):
        text = (project / name).read_text(encoding="utf-8")
        assert "hunter2-token-value" not in text
        assert "Bearer ${secret:CASE_TOKEN}" in text
    # unresolved (secret not set) vs resolved produces no phantom drift
    monkeypatch.delenv("CASE_TOKEN")
    main(["plan", str(project)])
    assert "plan matches the locked baseline" in capsys.readouterr().out


def test_unknown_environment_is_refused_not_silently_planned(project, capsys):
    assert main(["plan", str(project), "--environment", "nope"]) == 1
    assert "unknown environment 'nope'" in capsys.readouterr().out
    assert not (project / "plan.json").exists()


def test_run_rejects_a_non_positive_worker_count(project, capsys):
    assert main(["run", str(project), "--workers", "0"]) == 1
    assert "--workers must be 1 or more" in capsys.readouterr().out
