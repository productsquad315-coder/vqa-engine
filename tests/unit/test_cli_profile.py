"""`--profile` reaches the planner, and a non-default plan never becomes the baseline."""

import json
import shutil
from pathlib import Path

import pytest

from vqa.cli import main

FIXTURES = Path(__file__).parent.parent / "fixtures"


@pytest.fixture(autouse=True)
def _widget_api_key(monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")


@pytest.fixture()
def project(tmp_path):
    # The project's spec is referenced as ../sample_api/openapi.json.
    shutil.copytree(FIXTURES / "sample_api", tmp_path / "sample_api")
    shutil.copytree(FIXTURES / "sample_project", tmp_path / "project")
    return tmp_path / "project"


def _plan(project):
    return json.loads((project / "plan.json").read_text(encoding="utf-8"))


def test_the_default_plan_is_unchanged_and_carries_no_profile(project, capsys):
    assert main(["plan", str(project)]) == 0

    assert "profile" not in _plan(project)
    assert "profile:" not in capsys.readouterr().out


def test_a_strict_plan_blocks_inferred_checks_and_says_which_profile_it_is(project, capsys):
    assert main(["plan", str(project), "--profile", "strict"]) == 0

    plan = _plan(project)
    assert plan["profile"] == "strict"
    blocked = [t for t in plan["tests"] if (t.get("metadata") or {}).get("profile_policy")]
    assert blocked and all(t["blocked"] for t in blocked)
    assert "profile: strict" in capsys.readouterr().out


def test_a_strict_plan_can_not_be_locked_as_the_baseline(project, capsys):
    assert main(["plan", str(project), "--profile", "strict", "--lock"]) == 1

    assert "only the default observe profile" in capsys.readouterr().out
    assert not (project / "plan.lock.json").exists()


def test_an_unknown_profile_is_a_usage_error(project):
    with pytest.raises(SystemExit) as exit_info:
        main(["plan", str(project), "--profile", "yolo"])

    assert exit_info.value.code == 2


# -- the run summary leads with findings -------------------------------------


def test_the_run_summary_leads_with_findings_and_follows_with_raw_counts():
    from vqa.cli import _findings_summary_text

    sample = Path(__file__).parent.parent / "fixtures" / "findings" / "petstore_results_sample.json"
    text = _findings_summary_text(sample, {"Fail": 56, "Pass": 2, "Blocked": 3})

    lines = text.splitlines()
    assert lines[0].startswith("Findings: ") and "confirmed" in lines[0]
    assert lines[-1].startswith("Raw tests: ")
    assert all(ord(ch) < 128 for ch in text)


def test_a_run_with_nothing_to_cluster_has_no_findings_block(tmp_path):
    from vqa.cli import _findings_summary_text

    results = tmp_path / "results.json"
    results.write_text(json.dumps({"results": [
        {"test_id": "a", "status": "Pass", "operation_id": "a", "rule": "G1"},
    ]}), encoding="utf-8")

    assert _findings_summary_text(results, {"Pass": 1}) == ""
    assert _findings_summary_text(tmp_path / "missing.json", {}) == ""
