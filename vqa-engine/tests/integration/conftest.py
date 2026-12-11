import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent))  # so `fake_widget_api` is importable

from fake_widget_api.server import LiveServer  # noqa: E402

SAMPLE_PROJECT_SRC = Path(__file__).parent.parent / "fixtures" / "sample_project"


@pytest.fixture()
def live_server():
    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture()
def widget_project(tmp_path, live_server, monkeypatch):
    """A copy of the sample project, pointed at the live fake server."""
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    for name in ("qa.yaml", "resources.yaml"):
        (project_dir / name).write_text((SAMPLE_PROJECT_SRC / name).read_text(encoding="utf-8"), encoding="utf-8")
    _copy_dir(SAMPLE_PROJECT_SRC / "cases", project_dir / "cases")
    _copy_dir(SAMPLE_PROJECT_SRC / "data", project_dir / "data")

    qa_yaml = yaml.safe_load((project_dir / "qa.yaml").read_text(encoding="utf-8"))
    qa_yaml["spec"] = str((Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json").resolve())
    qa_yaml["environments"]["local"]["url"] = live_server.base_url
    (project_dir / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")

    return project_dir


def _copy_dir(src: Path, dst: Path) -> None:
    if not src.is_dir():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.rglob("*"):
        if item.is_file():
            rel = item.relative_to(src)
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(item.read_text(encoding="utf-8"), encoding="utf-8")
