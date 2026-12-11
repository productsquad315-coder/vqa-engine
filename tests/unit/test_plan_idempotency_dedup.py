"""G8 dedup: an operation whose repeat-call behavior a declared case
ALREADY hand-writes (sample_project's "activate an already active widget"
case ends with two identical patchWidget steps) must not also get an
auto-generated G8 test -- that would be a near-duplicate row, not new
coverage. A different mutating operation with no such declared case still
gets G8 generated normally.
"""

import shutil
from pathlib import Path

import pytest
import yaml

from vqa.config import load_qa_project
from vqa.plan import build_plan

SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


@pytest.fixture(autouse=True)
def _widget_api_key(monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")


@pytest.fixture()
def project_with_idempotency_configured(tmp_path):
    for name in ("qa.yaml", "resources.yaml"):
        shutil.copy(SAMPLE_PROJECT / name, tmp_path / name)
    shutil.copytree(SAMPLE_PROJECT / "cases", tmp_path / "cases")
    shutil.copytree(SAMPLE_PROJECT / "data", tmp_path / "data")

    qa_yaml = yaml.safe_load((tmp_path / "qa.yaml").read_text(encoding="utf-8"))
    qa_yaml["spec"] = str(SAMPLE_SPEC.resolve())
    qa_yaml["idempotency_conflict_status"] = 409
    (tmp_path / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")
    return tmp_path


def test_operation_with_a_declared_repeat_call_case_is_deduped(project_with_idempotency_configured):
    project = load_qa_project(project_with_idempotency_configured)
    plan = build_plan(project, "local")

    g8_operations = {t.operation_id for t in plan.tests if t.rule == "G8"}
    assert "patchWidget" not in g8_operations  # already covered by "activate an already active widget"
    assert "createWidget" in g8_operations  # no matching declared case -- generated normally
    assert "deleteWidget" in g8_operations

    dedup_skips = [s for s in plan.skips if s.rule == "G8" and s.operation_id == "patchWidget"]
    assert len(dedup_skips) == 1
    assert "already covers" in dedup_skips[0].reason


def test_deduped_operation_produces_no_duplicate_test_id(project_with_idempotency_configured):
    project = load_qa_project(project_with_idempotency_configured)
    plan = build_plan(project, "local")
    ids = [t.test_id for t in plan.tests]
    assert ids.count("patchWidget.repeat_call") == 0
    assert len(ids) == len(set(ids))  # build_plan itself would've raised on a real duplicate anyway


def test_operation_listed_in_idempotency_exceptions_gets_no_g8_test(project_with_idempotency_configured):
    # createWidget normally gets G8 generated (see
    # test_operation_with_a_declared_repeat_call_case_is_deduped above).
    # Declaring it under idempotency_exceptions -- e.g. because repeating
    # the call is harmless by design for this operation -- must suppress
    # that generation end-to-end, with a visible skip reason, while leaving
    # every other operation's G8 generation untouched.
    qa_yaml_path = project_with_idempotency_configured / "qa.yaml"
    qa_yaml = yaml.safe_load(qa_yaml_path.read_text(encoding="utf-8"))
    qa_yaml["idempotency_exceptions"] = ["createWidget"]
    qa_yaml_path.write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")

    project = load_qa_project(project_with_idempotency_configured)
    plan = build_plan(project, "local")

    g8_operations = {t.operation_id for t in plan.tests if t.rule == "G8"}
    assert "createWidget" not in g8_operations
    assert "deleteWidget" in g8_operations  # untouched by another operation's exemption

    exemption_skips = [s for s in plan.skips if s.rule == "G8" and s.operation_id == "createWidget"]
    assert len(exemption_skips) == 1
    assert "idempotency_exceptions" in exemption_skips[0].reason
