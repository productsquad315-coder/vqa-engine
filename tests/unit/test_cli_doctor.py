"""`qa doctor` validates setup without demanding runtime credentials."""

from pathlib import Path
from types import SimpleNamespace

import vqa.cli as cli_mod


def test_doctor_loads_project_without_resolving_runtime_secrets(tmp_path, monkeypatch, capsys):
    (tmp_path / "qa.yaml").write_text("environments: {local: {}}\n", encoding="utf-8")
    seen = {}

    def fake_load(project_dir, *, allow_unresolved_secrets=False):
        seen["project_dir"] = project_dir
        seen["allow_unresolved_secrets"] = allow_unresolved_secrets
        return SimpleNamespace(project_dir=Path(project_dir), qa_config=SimpleNamespace(integrations=[]))

    class Driver:
        chromium = firefox = webkit = SimpleNamespace(executable_path=__file__)

    class PlaywrightContext:
        def __enter__(self):
            return Driver()

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(cli_mod, "load_qa_project", fake_load)
    monkeypatch.setattr(cli_mod.importlib.metadata, "version", lambda _name: "test")
    monkeypatch.setitem(__import__("sys").modules, "playwright.sync_api", SimpleNamespace(sync_playwright=PlaywrightContext))

    assert cli_mod._cmd_doctor(SimpleNamespace(project_dir=str(tmp_path))) == 0
    assert seen == {"project_dir": tmp_path, "allow_unresolved_secrets": True}
    assert "Doctor found no blocking issues." in capsys.readouterr().out
