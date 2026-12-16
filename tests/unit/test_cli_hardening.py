"""Round-2 CLI scenarios: every failure a QA engineer can plausibly hit must
end as a sentence and a documented exit code, never a Python traceback."""

import json
import os
from pathlib import Path

import pytest
import yaml

import vqa.cli as cli_mod
from vqa.cli import main

SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


@pytest.fixture()
def project(tmp_path):
    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump({
            "spec": str(SAMPLE_SPEC),
            "environments": {"local": {"url": "http://127.0.0.1:8000"}},
            "validation_error_status": 422,
        }),
        encoding="utf-8",
    )
    return tmp_path


def _boom_parser(monkeypatch, exc):
    class Args:
        command = "plan"

        @staticmethod
        def func(_args):
            raise exc

    class Parser:
        def parse_args(self, argv):
            return Args

    monkeypatch.setattr(cli_mod, "build_parser", lambda: Parser())


def test_ctrl_c_is_a_sentence_and_exit_130(monkeypatch, capsys):
    _boom_parser(monkeypatch, KeyboardInterrupt())
    assert main(["plan"]) == 130
    assert "Interrupted" in capsys.readouterr().err


def test_unexpected_exception_is_a_sentence_not_a_traceback(monkeypatch, capsys):
    monkeypatch.delenv("QA_DEBUG", raising=False)
    _boom_parser(monkeypatch, RuntimeError("kaboom"))
    assert main(["plan"]) == 1
    err = capsys.readouterr().err
    assert "unexpected RuntimeError: kaboom" in err and "QA_DEBUG=1" in err
    assert "Traceback" not in err


def test_qa_debug_restores_the_traceback(monkeypatch):
    monkeypatch.setenv("QA_DEBUG", "1")
    _boom_parser(monkeypatch, RuntimeError("kaboom"))
    with pytest.raises(RuntimeError):
        main(["plan"])


def test_closed_stdin_during_a_prompt_is_a_sentence(monkeypatch, tmp_path, capsys):
    def no_stdin(*_args):
        raise EOFError

    monkeypatch.setattr("builtins.input", no_stdin)
    assert main(["init", str(tmp_path)]) == 1
    assert "no input was available" in capsys.readouterr().err


def test_describe_unknown_operation_prints_the_bare_sentence(project, capsys):
    assert main(["describe", str(project), "nope"]) == 1
    out = capsys.readouterr().out.strip()
    assert out.startswith("No operation called 'nope'") and not out.startswith('"')


def test_missing_project_folder_names_the_folder(tmp_path, capsys):
    missing = tmp_path / "nope"
    assert main(["lint", str(missing)]) == 1
    out = capsys.readouterr().out
    assert str(missing) in out and "does not exist" in out and "qa init" in out


@pytest.mark.parametrize("filename", ["qa.yaml", "resources.yaml", ".secrets.yaml"])
def test_non_utf8_config_file_is_a_sentence(project, capsys, filename):
    # Windows-1252 text saved by Notepad/Excel used to escape as UnicodeDecodeError.
    path = project / filename
    path.write_bytes((path.read_bytes() if path.exists() else b"") + b"\nX: caf\xe9\n")
    assert main(["lint", str(project)]) == 1
    out = capsys.readouterr().out
    assert filename in out and "UTF-8" in out


def test_corrupt_plan_lock_is_reported_not_crashed(project, capsys):
    (project / "plan.lock.json").write_text("{trunc", encoding="utf-8")
    assert main(["plan", str(project)]) == 1
    assert "plan.lock.json is unreadable" in capsys.readouterr().out
    # --lock is the documented way out.
    assert main(["plan", str(project), "--lock"]) == 0
    assert main(["plan", str(project)]) == 0


def test_bom_plan_lock_is_accepted(project, capsys):
    assert main(["plan", str(project), "--lock"]) == 0
    lock = project / "plan.lock.json"
    lock.write_bytes(b"\xef\xbb\xbf" + lock.read_bytes())
    capsys.readouterr()
    assert main(["plan", str(project)]) == 0
    assert "matches the locked baseline" in capsys.readouterr().out


def _fake_run_result(tmp_path, counts, exit_code=0):
    from vqa.orchestrate import RunFolderResult

    return RunFolderResult(
        run_dir=tmp_path, plan_path=tmp_path / "plan.json", results_path=tmp_path / "results.json",
        report_path=tmp_path / "r.xlsx", manifest_path=tmp_path / "m.json",
        pytest_exit_code=exit_code, counts=counts,
    )


@pytest.mark.parametrize("counts, expected", [
    ({"Pass": 5}, 0),
    ({"Pass": 3, "Blocked": 2}, 1),  # unverified is not green
    ({"Pass": 3, "Not Executed": 1}, 1),
])
def test_run_exit_code_is_zero_only_when_every_check_passed(project, monkeypatch, counts, expected):
    import vqa.orchestrate as orch

    monkeypatch.setattr(orch, "qa_run_full", lambda *a, **k: _fake_run_result(project, counts))
    assert main(["run", str(project)]) == expected


def test_run_keeps_a_nonzero_pytest_exit_code(project, monkeypatch):
    import vqa.orchestrate as orch

    monkeypatch.setattr(orch, "qa_run_full", lambda *a, **k: _fake_run_result(project, {"Fail": 1}, exit_code=1))
    assert main(["run", str(project)]) == 1


def test_run_with_a_k_filter_matching_nothing_is_a_sentence(project, monkeypatch, capsys):
    import vqa.orchestrate as orch

    # pytest.main returns 5 (nothing collected) and writes no results.json.
    monkeypatch.setattr(orch.pytest, "main", lambda args: 5)
    assert main(["run", str(project), "-k", "zzz_no_such_test"]) == 1
    assert "No checks matched the -k filter" in capsys.readouterr().out
    runs = project / "runs"
    assert not runs.exists() or not any(runs.iterdir())  # no half-built run folder


def _complete_run(project, name="2026-01-01_000000_u_local"):
    run = project / "runs" / name
    run.mkdir(parents=True)
    (run / "results.json").write_text(json.dumps({"results": []}), encoding="utf-8")
    (run / "run-manifest.json").write_text(json.dumps({"counts": {}}), encoding="utf-8")
    return run


def test_report_on_truncated_evidence_is_a_sentence(project, capsys):
    run = _complete_run(project)
    (run / "results.json").write_text('{"results": [', encoding="utf-8")
    assert main(["report", str(project)]) == 1
    out = capsys.readouterr().out
    assert "unreadable evidence" in out and "interrupted" in out


def test_report_mentions_newer_interrupted_run_folders(project, capsys):
    complete = _complete_run(project)
    partial = project / "runs" / "2026-01-02_000000_u_local"
    partial.mkdir()
    (partial / "plan.json").write_text("{}", encoding="utf-8")
    later = complete.stat().st_mtime + 100
    os.utime(partial, (later, later))
    main(["report", str(project)])
    assert "no run-manifest.json" in capsys.readouterr().out


def test_report_exits_nonzero_when_checks_were_blocked(project):
    run = _complete_run(project)
    (run / "results.json").write_text(
        json.dumps({"results": [{"test_id": "t", "status": "Blocked"}]}), encoding="utf-8")
    (run / "run-manifest.json").write_text(json.dumps({"counts": {"Blocked": 1}}), encoding="utf-8")
    assert main(["report", str(project), "--run-dir", str(run)]) == 1


def test_help_documents_exit_codes(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    assert "Exit codes:" in capsys.readouterr().out


# -- interrupted runs, full disks and busy projects are one sentence each --------------


def test_report_refuses_a_run_that_never_finished(tmp_path, capsys):
    from vqa.cli import main
    from vqa.run_bundle import INCOMPLETE_MARKER_NAME

    run = tmp_path / "runs" / "2026-01-01_000000_me_local"
    run.mkdir(parents=True)
    (run / INCOMPLETE_MARKER_NAME).write_text("started\n", encoding="utf-8")
    (run / "results.json").write_text('{"results": []}', encoding="utf-8")
    (run / "run-manifest.json").write_text("{}", encoding="utf-8")

    assert main(["report", str(tmp_path), "--run-dir", str(run)]) == 1

    out = capsys.readouterr().out
    assert "did not finish" in out and "not trustworthy" in out


def test_a_full_disk_and_a_busy_project_are_reported_as_plain_sentences(monkeypatch, capsys):
    import vqa.cli as cli
    from vqa.atomic_io import AtomicWriteError, LockTimeoutError

    for error, expected in (
        (AtomicWriteError("Could not write plan.json: the disk is full."), "disk is full"),
        (LockTimeoutError("Another Govi Testing Engine command (pid 4242) is using this project; try again shortly."), "pid 4242"),
    ):
        parser = cli.build_parser()
        monkeypatch.setattr(cli, "build_parser", lambda parser=parser, error=error: _failing(parser, error))
        assert cli.main(["lint", "."]) == 1
        captured = capsys.readouterr()
        assert expected in captured.err and "unexpected" not in captured.err


def _failing(parser, error):
    import argparse

    def boom(_args):
        raise error

    original = parser.parse_args

    def parse(argv=None):
        namespace = original(argv)
        namespace.func = boom
        return namespace

    wrapper = argparse.ArgumentParser()
    wrapper.parse_args = parse  # type: ignore[method-assign]
    return wrapper
