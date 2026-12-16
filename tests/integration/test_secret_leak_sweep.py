"""End-to-end secret-leak sweep (permanent regression gate).

README rule: "Secrets never touch the shared project folder in plaintext."
Canary secrets enter through every config door and every server-side door,
every CLI command runs, and everything produced (project dir, run folders,
xlsx parts, allure/junit, stdout/stderr, pytest output, logging) is scanned
for each canary in plain / URL / base64 / JSON / XML-escaped / fragment form.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

from vqa import cli

from leak_sweep_support import (
    CANARIES, SERVER_CANARIES, FakeApi, build_project, scan_text, scan_tree,
)


def _qa(capsys, hits, label, *argv) -> int:
    code = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    scan_text(f"{label}:stdout", out.out, hits)
    scan_text(f"{label}:stderr", out.err, hits)
    return code


def _latest_run(project: Path) -> Path:
    runs = sorted((project / "runs").iterdir())
    return runs[-1]


@pytest.fixture()
def swept(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("QA_DEBUG", "")
    monkeypatch.setenv("GOVI_REQUEST_TIMEOUT_MS", "5000")
    with FakeApi() as api:
        project = build_project(tmp_path / "project", api.url, monkeypatch)
        yield api, project


def test_no_canary_reaches_any_artifact(swept, capsys, caplog):
    api, project = swept
    hits: list[str] = []
    caplog.set_level(logging.DEBUG)

    _qa(capsys, hits, "check", "check", project)
    _qa(capsys, hits, "plan", "plan", project)
    _qa(capsys, hits, "plan-lock", "plan", project, "--lock")
    _qa(capsys, hits, "lint", "lint", project)
    _qa(capsys, hits, "plan-strict", "plan", project, "--profile", "strict", "--out", project / "plan.strict.json")

    api.fail_delete = False
    _qa(capsys, hits, "run-observe", "run", project, "-k", "sweep", "--junit-xml", project / "junit.xml")
    first_run = _latest_run(project)
    _qa(capsys, hits, "run-strict", "run", project, "--profile", "strict", "-k", "sweep")
    _qa(capsys, hits, "run-readonly", "run", project, "--read-only", "-k", "sweep")
    _qa(capsys, hits, "run-workers", "run", project, "--workers", "2", "-k", "sweep or ui")
    _qa(capsys, hits, "run-ui", "run", project, "-k", "ui", "--verbose")
    _qa(capsys, hits, "run-verbose", "run", project, "--verbose", "-k", "echo_fails or login_flow or server_error or transport_error")

    api.fail_delete = True
    _qa(capsys, hits, "run-cleanup-fail", "run", project, "-k", "createItem or fixture or item")
    runs = sorted((project / "runs").iterdir())
    needing_cleanup = [r for r in runs if (r / "cleanup-required.json").is_file()]

    _qa(capsys, hits, "report", "report", project)
    _qa(capsys, hits, "report-run", "report", project, "--run-dir", first_run)
    _qa(capsys, hits, "compare", "compare", runs[0], runs[-1])
    _qa(capsys, hits, "verify", "verify-run", first_run)
    _qa(capsys, hits, "allure", "export-allure", first_run, "--out", project / "allure-out")
    _qa(capsys, hits, "review", "review-fixtures", project)
    _qa(capsys, hits, "review-json", "review-fixtures", project, "--json")
    _qa(capsys, hits, "describe", "describe", project)
    _qa(capsys, hits, "suggest", "suggest-fixtures", project)
    for run in needing_cleanup:
        _qa(capsys, hits, "cleanup-dry", "cleanup", run)
        _qa(capsys, hits, "cleanup-yes", "cleanup", run, "--yes")

    scan_text("logging", caplog.text, hits)
    scanned = scan_tree(project, hits)

    # Non-vacuous: the secrets really reached the API, runs really happened.
    sent = " ".join(f"{r['path']} {r['body']} {sorted(r['headers'].items())}" for r in api.seen)
    for name in ("CANARY_KEY", "CANARY_TENANT", "CANARY_ENVTOK", "CANARY_PATH", "CANARY_QUERY", "CANARY_HDR",
                 "CANARY_PW", "CANARY_FIXTURE", "CANARY_DATA"):
        assert CANARIES[name] in sent or json.dumps(CANARIES[name])[1:-1] in sent, f"{name} never reached the API; the sweep would be vacuous"
    assert SERVER_CANARIES["SRV_TOKEN"] in sent
    assert scanned > 20
    assert len(runs) >= 5
    assert needing_cleanup, "the cleanup-failure run should have written cleanup-required.json"

    assert not hits, "secret canaries leaked:\n" + "\n".join(sorted(set(hits)))
