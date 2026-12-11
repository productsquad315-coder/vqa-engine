from pathlib import Path

import pytest

from vqa.config import load_qa_project
from vqa.plan import build_plan

SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"


@pytest.fixture(autouse=True)
def _widget_api_key(monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")


def test_plan_is_in_spec_document_order_with_happy_boundary_required_suborder():
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local")

    createwidget_ids = [t.test_id for t in plan.tests if t.operation_id == "createWidget"]
    assert createwidget_ids[0] == "createWidget.happy"
    rules_in_order = [t.rule for t in plan.tests if t.operation_id == "createWidget"]
    # G1 before any G2, all G2 before any G3
    first_g3 = rules_in_order.index("G3")
    assert "G2" not in rules_in_order[first_g3:]
    assert rules_in_order[0] == "G1"


def test_plan_has_no_duplicate_ids():
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local")
    ids = [t.test_id for t in plan.tests]
    assert len(ids) == len(set(ids))


def test_plan_twice_is_byte_identical(tmp_path):
    from vqa.plan import write_plan_json

    project = load_qa_project(SAMPLE_PROJECT)
    plan_a = build_plan(project, "local")
    plan_b = build_plan(project, "local")

    path_a = tmp_path / "a.json"
    path_b = tmp_path / "b.json"
    write_plan_json(plan_a, path_a)
    write_plan_json(plan_b, path_b)

    assert path_a.read_bytes() == path_b.read_bytes()


def test_plan_defaults_to_first_declared_environment():
    project = load_qa_project(SAMPLE_PROJECT)
    plan_default = build_plan(project)
    plan_explicit = build_plan(project, "local")
    assert [t.test_id for t in plan_default.tests] == [t.test_id for t in plan_explicit.tests]
