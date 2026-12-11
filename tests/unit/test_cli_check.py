"""`qa check` keeps the beginner preflight sequence network-free."""

from types import SimpleNamespace

import vqa.cli as cli_mod


def test_check_runs_doctor_lint_then_plan(tmp_path, monkeypatch, capsys):
    (tmp_path / "qa.yaml").write_text("environments: {local: {}}\n", encoding="utf-8")
    calls = []

    monkeypatch.setattr(cli_mod, "_cmd_doctor", lambda args: calls.append(("doctor", args.project_dir)) or 0)
    monkeypatch.setattr(cli_mod, "_cmd_lint", lambda args: calls.append(("lint", args.project_dir)) or 0)
    monkeypatch.setattr(cli_mod, "_cmd_plan", lambda args: calls.append(("plan", args.project_dir, args.environment, args.lock)) or 0)

    assert cli_mod._cmd_check(SimpleNamespace(project_dir=str(tmp_path), environment="local", out=None)) == 0
    assert calls == [
        ("doctor", str(tmp_path)),
        ("lint", str(tmp_path)),
        ("plan", str(tmp_path), "local", False),
    ]
    assert "no requests will be sent" in capsys.readouterr().out


def test_check_stops_when_no_project_configuration_exists(tmp_path, capsys):
    assert cli_mod._cmd_check(SimpleNamespace(project_dir=str(tmp_path), environment=None, out=None)) == 1
    assert "qa init" in capsys.readouterr().out
