from pathlib import Path

import pytest

from vqa.config import load_qa_project
from vqa.plan import build_plan

SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"


@pytest.fixture(autouse=True)
def _widget_api_key(monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")


def _declared(plan):
    return [t for t in plan.tests if t.rule == "declared_case"]


def test_declared_cases_appended_after_all_generated_tests():
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local")
    rules = [t.rule for t in plan.tests]
    first_declared = rules.index("declared_case")
    assert set(rules[:first_declared]) <= {"G1", "G2", "G3", "G6", "G12"}
    assert all(r == "declared_case" for r in rules[first_declared:])


def test_expandable_case_produces_one_test_per_matching_operation_with_scoped_ids():
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local")
    ids = {t.test_id for t in _declared(plan) if t.metadata.get("case_name") == "missing API key is rejected"}
    assert ids == {
        "case.auth.missing_api_key_is_rejected.createWidget",
        "case.auth.missing_api_key_is_rejected.getWidget",
        "case.auth.missing_api_key_is_rejected.patchWidget",
        "case.auth.missing_api_key_is_rejected.deleteWidget",
        "case.auth.missing_api_key_is_rejected.getWidgetAudit",
    }


def test_expanded_case_removes_the_declared_header_from_each_request():
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local")
    test = next(t for t in _declared(plan) if t.test_id == "case.auth.missing_api_key_is_rejected.createWidget")
    assert "X-Widget-API-Key" not in test.request["headers"]
    assert test.expected_status == 401


def test_workflow_case_gets_a_single_unscoped_id():
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local")
    workflow_tests = [t for t in _declared(plan) if t.metadata.get("kind") == "workflow"]
    assert len(workflow_tests) == 1
    assert workflow_tests[0].test_id == "case.auth.activate_an_already_active_widget"
    assert len(workflow_tests[0].metadata["workflow_steps"]) == 3


def test_case_source_is_carried_through_to_the_plan():
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local")
    test = next(t for t in _declared(plan) if t.test_id == "case.auth.missing_api_key_is_rejected.createWidget")
    assert test.metadata["source"] == "guess -- confirm with dev"


def test_case_ordering_is_deterministic_across_files_and_within_a_file(tmp_path, monkeypatch):
    import yaml

    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    spec_path = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"
    (project_dir / "qa.yaml").write_text(
        yaml.safe_dump(
            {
                "spec": str(spec_path),
                "environments": {"local": {"url": "http://127.0.0.1:8000"}},
                "validation_error_status": 422,
            }
        ),
        encoding="utf-8",
    )
    cases_dir = project_dir / "cases"
    cases_dir.mkdir()
    (cases_dir / "z_file.yaml").write_text(
        yaml.safe_dump([{"name": "z first", "operation": "healthCheck", "expect": {"status": 200}}]),
        encoding="utf-8",
    )
    (cases_dir / "a_file.yaml").write_text(
        yaml.safe_dump(
            [
                {"name": "a first", "operation": "healthCheck", "expect": {"status": 200}},
                {"name": "a second", "operation": "healthCheck", "expect": {"status": 200}},
            ]
        ),
        encoding="utf-8",
    )

    project = load_qa_project(project_dir)
    plan = build_plan(project, "local")
    declared_ids = [t.test_id for t in _declared(plan)]
    assert declared_ids == [
        "case.a_file.a_first",
        "case.a_file.a_second",
        "case.z_file.z_first",
    ]


# -- a case's own path override must un-block what the bare baseline couldn't resolve ----


def test_case_literal_path_override_is_not_blocked_even_with_no_fixture_configured():
    from vqa.baseline.qa_data import QAData
    from vqa.config import CaseDef, ResourcesConfig
    from vqa.contract import load_contract
    from vqa.plan.declared_cases import _build_single_case_request

    contract = load_contract(Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json")
    case = CaseDef(name="x", operation="getWidget", path={"widget_id": "abc123"}, expect={"status": 200})
    request, blocked, reason = _build_single_case_request(
        "getWidget", case, contract, QAData(), ResourcesConfig()
    )
    assert blocked is False and reason is None
    assert request["path"] == {"widget_id": "abc123"}


def test_a_case_that_does_not_supply_the_path_param_is_still_blocked():
    from vqa.baseline.qa_data import QAData
    from vqa.config import CaseDef, ResourcesConfig
    from vqa.contract import load_contract
    from vqa.plan.declared_cases import _build_single_case_request

    contract = load_contract(Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json")
    case = CaseDef(name="y", operation="getWidget", expect={"status": 200})
    _, blocked, reason = _build_single_case_request("getWidget", case, contract, QAData(), ResourcesConfig())
    assert blocked is True
    assert "widget_id" in reason


def test_unresolved_blocked_reasons_only_matches_the_known_fixture_message_shape():
    from vqa.plan.declared_cases import _unresolved_blocked_reasons

    # An unrelated reason string (not the builder's one known shape) is left
    # alone rather than guessed at.
    reasons = ["some other kind of problem entirely"]
    assert _unresolved_blocked_reasons(reasons, case_path={}) == reasons


def test_unresolved_blocked_reasons_leaves_unmatched_params_blocked():
    from vqa.plan.declared_cases import _unresolved_blocked_reasons

    reasons = ["path.widget_id needs a bound fixture -- none configured in resources.yaml"]
    assert _unresolved_blocked_reasons(reasons, case_path={"other_param": "x"}) == reasons
    assert _unresolved_blocked_reasons(reasons, case_path={"widget_id": "abc123"}) == []
