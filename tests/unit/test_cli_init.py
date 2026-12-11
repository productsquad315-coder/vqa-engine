"""`qa init` creates a reviewable configuration and never makes a request."""

import yaml

from vqa.cli import main


def test_init_non_interactive_writes_an_api_project(tmp_path, capsys):
    assert main([
        "init", str(tmp_path), "--non-interactive",
        "--api-url", "https://staging.example.test/",
        "--spec", "openapi.yaml",
        "--environment", "qa",
        "--validation-error-status", "422",
    ]) == 0

    config = yaml.safe_load((tmp_path / "qa.yaml").read_text(encoding="utf-8"))
    assert config == {
        "environments": {"qa": {"url": "https://staging.example.test"}},
        "spec": "openapi.yaml",
        "validation_error_status": 422,
    }
    assert "qa plan" in capsys.readouterr().out


def test_init_interactive_writes_an_api_project(tmp_path, monkeypatch):
    answers = iter(["staging", "http://127.0.0.1:3000", ""])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))

    assert main(["init", str(tmp_path)]) == 0

    config = yaml.safe_load((tmp_path / "qa.yaml").read_text(encoding="utf-8"))
    assert config == {
        "environments": {"staging": {"url": "http://127.0.0.1:3000"}},
    }


def test_init_never_overwrites_without_force(tmp_path, capsys):
    original = "environments: {keep: {url: https://keep.example.test}}\n"
    (tmp_path / "qa.yaml").write_text(original, encoding="utf-8")

    assert main(["init", str(tmp_path), "--non-interactive", "--api-url", "https://new.example.test"]) == 1
    assert (tmp_path / "qa.yaml").read_text(encoding="utf-8") == original
    assert "Nothing changed" in capsys.readouterr().out


def test_init_requires_a_url_when_non_interactive(tmp_path, capsys):
    assert main(["init", str(tmp_path), "--non-interactive"]) == 1
    assert not (tmp_path / "qa.yaml").exists()
    assert "Provide --api-url" in capsys.readouterr().out
