"""The first-run commands: `qa demo`, `qa try`, `qa new`, `qa open`, and the bare `qa` screen."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from vqa.cli import main
from vqa.demo.api import OPENAPI
from vqa.quickstart import QuickstartError, is_local_url, latest_report, project_from_spec

CORPUS = Path(__file__).parent.parent / "fixtures" / "swagger2_corpus"


def _write_spec(path: Path, document: dict) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _minimal(servers=None, **extra):
    document = {
        "openapi": "3.0.3", "info": {"title": "t", "version": "1"},
        "paths": {"/ping": {"get": {"operationId": "ping", "responses": {"200": {"description": "ok"}}}}},
        **extra,
    }
    if servers is not None:
        document["servers"] = servers
    return document


# -- the first screen --------------------------------------------------------------


def test_the_first_screen_leads_with_the_fast_ways_in_and_keeps_the_full_workflow(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out

    assert out.index("qa demo") < out.index("qa init .")
    for line in ("qa demo", "qa try openapi.json", "qa new openapi.json", "qa open", "qa run .", "qa check ."):
        assert line in out


def test_the_bare_command_inside_a_project_says_what_to_do_next(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main([]) == 0
    assert "This folder is a Govi Testing Engine project" not in capsys.readouterr().out

    (tmp_path / "qa.yaml").write_text("environments: {}\n", encoding="utf-8")
    assert main([]) == 0
    assert "This folder is a Govi Testing Engine project" in capsys.readouterr().out


# -- turning a contract into a project ---------------------------------------------


def test_a_project_is_built_from_a_contract_with_the_address_taken_from_the_spec(tmp_path):
    spec = _write_spec(tmp_path / "api.json", _minimal(servers=[{"url": "https://api.example.test/v2/"}]))

    project = project_from_spec(str(spec), tmp_path / "proj", environment="try")

    assert project.base_url == "https://api.example.test/v2"
    config = yaml.safe_load((tmp_path / "proj" / "qa.yaml").read_text(encoding="utf-8"))
    assert config["environments"]["try"]["url"] == "https://api.example.test/v2"
    assert config["spec"] == "openapi.json" and (tmp_path / "proj" / "openapi.json").is_file()


def test_the_validation_status_follows_what_the_contract_declares(tmp_path):
    document = _minimal(servers=[{"url": "http://127.0.0.1:1"}])
    document["paths"]["/things"] = {"post": {
        "operationId": "makeThing",
        "requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}},
        "responses": {"201": {"description": "ok"}, "422": {"description": "bad"}},
    }}

    project = project_from_spec(str(_write_spec(tmp_path / "api.json", document)), tmp_path / "p")

    assert project.validation_error_status == 422


def test_operations_without_a_success_response_are_excluded_instead_of_blocking_day_one(tmp_path):
    document = _minimal(servers=[{"url": "http://127.0.0.1:1"}])
    document["paths"]["/gone"] = {"delete": {"operationId": "removeIt", "responses": {"404": {"description": "none"}}}}

    project = project_from_spec(str(_write_spec(tmp_path / "api.json", document)), tmp_path / "p")

    assert project.coverage_exceptions == ["removeIt"]
    assert any("coverage_exceptions" in note for note in project.notes)


def test_a_swagger_2_contract_is_converted_and_its_address_assembled(tmp_path):
    source = next(CORPUS.glob("*.json"))
    document = json.loads(source.read_text(encoding="utf-8"))
    document["host"] = "api.example.test"
    document["basePath"] = "/v1"
    document["schemes"] = ["https"]

    project = project_from_spec(str(_write_spec(tmp_path / "swagger.json", document)), tmp_path / "p")

    assert project.base_url == "https://api.example.test/v1" and project.operations >= 1
    assert json.loads((tmp_path / "p" / "openapi.json").read_text(encoding="utf-8"))["openapi"].startswith("3.")


@pytest.mark.parametrize("make, message", [
    (lambda tmp: str(tmp / "nope.json"), "not found"),
    (lambda tmp: str(_write_spec(tmp / "x.json", {"hello": "world"})), "does not look like an OpenAPI"),
    (lambda tmp: str(_write_spec(tmp / "y.json", _minimal())), "--url"),
])
def test_a_beginners_mistakes_get_one_actionable_sentence(tmp_path, make, message):
    with pytest.raises(QuickstartError, match=message):
        project_from_spec(make(tmp_path), tmp_path / "p")


def test_a_credential_embedded_in_the_url_is_refused(tmp_path):
    spec = _write_spec(tmp_path / "api.json", _minimal())

    with pytest.raises(QuickstartError, match="user name or password"):
        project_from_spec(str(spec), tmp_path / "p", url="https://user:pw@api.example.test")


def test_only_loopback_addresses_count_as_local():
    assert is_local_url("http://127.0.0.1:8000") and is_local_url("http://localhost:3000")
    assert not is_local_url("https://api.example.test") and not is_local_url("http://10.0.0.5")


# -- qa try: nothing is sent to a remote host without an explicit go-ahead ---------------


def test_try_stops_before_contacting_a_remote_host_unless_confirmed(tmp_path, monkeypatch, capsys):
    spec = _write_spec(tmp_path / "api.json", _minimal(servers=[{"url": "https://api.example.test"}]))
    monkeypatch.setattr("vqa.orchestrate.qa_run_full", lambda *a, **k: pytest.fail("a request would have been sent"))

    code = main(["try", str(spec), "--dir", str(tmp_path / "t")])

    out = capsys.readouterr().out
    assert code == 1 and "READ-ONLY" in out and "--yes" in out and "Stopped before sending anything" in out


def test_try_reports_a_bad_spec_without_a_traceback(tmp_path, capsys):
    assert main(["try", str(tmp_path / "missing.yaml"), "--dir", str(tmp_path / "t")]) == 1
    assert "not found" in capsys.readouterr().out


# -- qa new -----------------------------------------------------------------------------


def test_new_creates_a_project_and_will_not_overwrite_one_without_force(tmp_path, capsys):
    spec = _write_spec(tmp_path / "api.json", _minimal(servers=[{"url": "http://127.0.0.1:9"}]))
    target = tmp_path / "proj"

    assert main(["new", str(spec), "--dir", str(target)]) == 0
    out = capsys.readouterr().out
    assert (target / "qa.yaml").is_file() and "qa check" in out and "qa run -r" in out

    (target / "qa.yaml").write_text("# my edits\nenvironments: {}\n", encoding="utf-8")
    assert main(["new", str(spec), "--dir", str(target)]) == 1
    assert "already exists" in capsys.readouterr().out
    assert (target / "qa.yaml").read_text(encoding="utf-8").startswith("# my edits")


def test_new_tells_the_user_when_operations_need_credentials(tmp_path, capsys):
    document = _minimal(servers=[{"url": "http://127.0.0.1:9"}])
    document["components"] = {"securitySchemes": {"k": {"type": "apiKey", "in": "header", "name": "X-Key"}}}
    document["security"] = [{"k": []}]

    assert main(["new", str(_write_spec(tmp_path / "api.json", document)), "--dir", str(tmp_path / "p")]) == 0

    assert "need authentication" in capsys.readouterr().out


def test_new_writes_a_commented_header_example_when_operations_need_credentials(tmp_path):
    document = _minimal(servers=[{"url": "http://127.0.0.1:9"}])
    document["components"] = {"securitySchemes": {"k": {"type": "apiKey", "in": "header", "name": "X-Key"}}}
    document["security"] = [{"k": []}]

    project_dir = tmp_path / "p"
    assert main(["new", str(_write_spec(tmp_path / "api.json", document)), "--dir", str(project_dir)]) == 0

    qa_yaml_text = (project_dir / "qa.yaml").read_text(encoding="utf-8")
    assert "# headers:" in qa_yaml_text
    assert "#   Authorization: Bearer ${secret:API_TOKEN}" in qa_yaml_text
    # The hint is commented out: it must not become a real, active header.
    parsed = yaml.safe_load(qa_yaml_text)
    assert "headers" not in parsed["environments"]["default"]


def test_new_adds_no_header_hint_when_nothing_needs_authentication(tmp_path):
    spec = _write_spec(tmp_path / "api.json", _minimal(servers=[{"url": "http://127.0.0.1:9"}]))
    project_dir = tmp_path / "p"
    assert main(["new", str(spec), "--dir", str(project_dir)]) == 0

    qa_yaml_text = (project_dir / "qa.yaml").read_text(encoding="utf-8")
    assert "# headers:" not in qa_yaml_text


def test_onboard_contract_creates_a_project_and_explains_coverage(tmp_path, capsys):
    spec = _write_spec(tmp_path / "api.json", _minimal(servers=[{"url": "http://127.0.0.1:9"}]))
    destination = tmp_path / "api-qa"

    assert main(["onboard", str(spec), "--dir", str(destination)]) == 0

    output = capsys.readouterr().out
    assert (destination / "qa.yaml").is_file()
    assert "Coverage confidence:" in output


def test_preview_run_is_safe_and_writes_a_machine_readable_preview(tmp_path, capsys):
    spec = _write_spec(tmp_path / "api.json", _minimal(servers=[{"url": "http://127.0.0.1:9"}]))
    destination = tmp_path / "api-qa"
    assert main(["onboard", str(spec), "--dir", str(destination)]) == 0
    capsys.readouterr()

    assert main(["preview-run", str(destination)]) == 0

    preview = json.loads((destination / "preview-run.json").read_text(encoding="utf-8"))
    assert preview["counts"]["reads"] >= 1
    assert preview["requires_write_approval"] is False
    assert "No writes are planned" in capsys.readouterr().out


def test_run_requires_explicit_write_approval_before_it_invokes_the_engine(tmp_path, monkeypatch, capsys):
    document = _minimal(servers=[{"url": "http://127.0.0.1:9"}])
    document["paths"]["/things"] = {"post": {
        "operationId": "createThing",
        "requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}},
        "responses": {"201": {"description": "created"}},
    }}
    spec = _write_spec(tmp_path / "api.json", document)
    destination = tmp_path / "api-qa"
    assert main(["onboard", str(spec), "--dir", str(destination)]) == 0
    capsys.readouterr()
    monkeypatch.setattr("vqa.orchestrate.qa_run_full", lambda *a, **k: pytest.fail("engine should not run"))

    assert main(["run", str(destination)]) == 1
    assert "--approve-writes" in capsys.readouterr().out


# -- qa open ------------------------------------------------------------------------------


def test_open_finds_the_newest_report_and_can_just_print_it(tmp_path, capsys):
    older = tmp_path / "vqa-try" / "runs" / "a"
    newer = tmp_path / "vqa-try" / "runs" / "b"
    for folder in (older, newer):
        folder.mkdir(parents=True)
    (older / "x_QA_Report.xlsx").write_bytes(b"old")
    (newer / "x_QA_Report.xlsx").write_bytes(b"new")
    import os
    os.utime(older / "x_QA_Report.xlsx", (1, 1))

    assert latest_report([tmp_path / "vqa-try"]) == newer / "x_QA_Report.xlsx"
    assert main(["open", "--dir", str(tmp_path / "vqa-try"), "--print"]) == 0
    assert "b" in capsys.readouterr().out


def test_open_with_nothing_to_open_points_to_the_demo(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    assert main(["open"]) == 1

    assert "qa demo" in capsys.readouterr().out


def test_run_has_a_short_read_only_flag():
    from vqa.cli import build_parser

    args = build_parser().parse_args(["run", ".", "-r"])

    assert args.read_only is True


# -- a downloaded spec is untrusted input --------------------------------------------------


def _alias_bomb() -> str:
    lines = ["openapi: 3.0.3", "x-bomb-0: &b0 [x, x, x, x, x, x, x, x, x, x]"]
    for level in range(1, 10):
        lines.append(f"x-bomb-{level}: &b{level} [" + ", ".join([f"*b{level - 1}"] * 10) + "]")
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("name, text, expected", [
    ("bomb.yaml", _alias_bomb(), "expands to more than"),
    ("deep.yaml", "openapi: 3.0.3\nx: " + "[" * 3000 + "]" * 3000 + "\n", "nested"),
    ("dupes.yaml", "openapi: 3.0.3\ninfo: {title: a, title: b}\n", "duplicate"),
])
def test_try_and_new_refuse_hostile_specs_with_one_sentence_and_quickly(tmp_path, name, text, expected):
    import subprocess
    import sys
    import time

    spec = tmp_path / name
    spec.write_text(text, encoding="utf-8")
    for command in (["try", str(spec), "--url", "http://127.0.0.1:9", "--dir", str(tmp_path / "t")],
                    ["new", str(spec), "--url", "http://127.0.0.1:9", "--dir", str(tmp_path / "n")]):
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-m", "vqa.cli", *command], capture_output=True, text=True, timeout=90)

        assert done.returncode == 1, done.stdout + done.stderr
        assert expected in done.stdout.lower() or expected in done.stdout, done.stdout
        assert "Traceback" not in done.stdout + done.stderr
        assert time.monotonic() - started < 60


def test_a_local_yaml_spec_with_yaml_1_2_scalars_is_read_as_the_author_meant(tmp_path):
    spec = tmp_path / "api.yaml"
    spec.write_text(
        "openapi: 3.0.3\ninfo: {title: t, version: '1'}\nservers: [{url: 'http://127.0.0.1:9'}]\n"
        "paths:\n  /ping:\n    get:\n      operationId: ping\n      responses:\n        '200': {description: 'on'}\n",
        encoding="utf-8",
    )

    project = project_from_spec(str(spec), tmp_path / "p")

    assert project.operations == 1
