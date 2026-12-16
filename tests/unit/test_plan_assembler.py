from pathlib import Path
from dataclasses import replace

import pytest

from vqa.config import ResourcesConfig, load_qa_project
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


def test_final_write_gate_blocks_unowned_mutations_from_every_rule():
    project = replace(load_qa_project(SAMPLE_PROJECT), resources=ResourcesConfig())
    plan = build_plan(project, "local", enforce_coverage=False)
    create_tests = [
        test for test in plan.tests
        if test.operation_id == "createWidget" and test.rule in {"G1", "G2", "G3", "G6", "G12", "G13"}
    ]
    assert create_tests
    assert all(test.blocked for test in create_tests)
    assert all("ownership and cleanup" in test.blocked_reason for test in create_tests)


def test_read_only_plan_blocks_every_mutating_operation_but_not_reads():
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local", enforce_coverage=False, read_only=True)
    methods = {operation.operation_id: operation.method for operation in project.contract.operations}
    mutating = [test for test in plan.tests if methods.get(test.operation_id) in {"POST", "PUT", "PATCH", "DELETE"}]
    reads = [test for test in plan.tests if methods.get(test.operation_id) == "GET"]
    assert mutating and all(test.blocked for test in mutating)
    assert reads and any(not test.blocked for test in reads)


# -- authored cases and the final write gate ---------------------------------


def _unowned_project_with_cases(*cases):
    from vqa.config import LoadedCases

    project = load_qa_project(SAMPLE_PROJECT)
    return replace(
        project, resources=ResourcesConfig(), cases=LoadedCases(by_file={"authored.yaml": list(cases)}),
    )


def _declared(plan):
    return {test.test_id: test for test in plan.tests if test.rule == "declared_case"}


def test_explicitly_named_authored_write_runs_without_resources_and_records_its_policy():
    from vqa.config import CaseDef, ExpectBlock

    project = _unowned_project_with_cases(
        CaseDef(name="named write", operation="createWidget", expect=ExpectBlock(status=201)),
    )
    [test] = _declared(build_plan(project, "local", enforce_coverage=False)).values()

    assert not test.blocked
    assert "no cleanup" in test.metadata["mutation_policy"]


def test_authored_write_is_still_blocked_by_a_read_only_run():
    from vqa.config import CaseDef, ExpectBlock

    project = _unowned_project_with_cases(
        CaseDef(name="named write", operation="createWidget", expect=ExpectBlock(status=201)),
    )
    [test] = _declared(build_plan(project, "local", enforce_coverage=False, read_only=True)).values()

    assert test.blocked
    assert "read-only" in test.blocked_reason


def test_a_fan_out_case_never_gets_the_authored_write_allowance():
    from vqa.config import AllExcept, CaseDef, ExpectBlock

    project = _unowned_project_with_cases(
        CaseDef(
            name="every operation", operations=AllExcept(all_except=["healthCheck"]),
            remove_headers=["X-Widget-API-Key"], expect=ExpectBlock(status=401),
        ),
    )
    methods = {op.operation_id: op.method for op in project.contract.operations}
    writes = {
        test.operation_id: test
        for test in _declared(build_plan(project, "local", enforce_coverage=False)).values()
        if methods[test.operation_id] in {"POST", "PUT", "PATCH", "DELETE"}
    }

    assert writes and all(test.blocked for test in writes.values())
    # createWidget has no unbound fixture, so only the ownership gate stops it.
    assert "ownership and cleanup" in writes["createWidget"].blocked_reason


def test_a_rules_specific_mutation_policy_survives_the_final_gate():
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local")

    happy = next(test for test in plan.tests if test.test_id == "createWidget.happy")

    assert happy.metadata["mutation_policy"] == "creates GOVI-owned resource 'widget'; cleanup uses deleteWidget"


def test_async_job_start_on_a_mutating_method_is_not_blocked_by_the_write_gate():
    """Regression: _RESOURCE_MANAGED_MUTATION_KINDS (the final mutation-safety
    gate's allowlist of kinds the engine itself manages cleanup for) was
    missing "async_job". A G16 job-start operation using a mutating HTTP
    method (PATCH/POST/PUT/DELETE) -- the normal case for a real "start an
    async job" endpoint -- fell through every other allowance (it is not a
    create/cleanup operation, carries no fixture placeholder in its request)
    straight to the final "no reviewed Govi Testing Engine ownership and cleanup policy"
    block, making G16 unconditionally dead for any project where the start
    operation mutates. patchWidget (PATCH /widgets/{widget_id}) is neither
    createWidget nor deleteWidget, isolating this allowance from every other
    branch of the gate."""
    from vqa.config import AsyncJobDef, AsyncJobPollDef

    project = load_qa_project(SAMPLE_PROJECT)
    qa_config = project.qa_config.model_copy(update={
        "async_jobs": [AsyncJobDef(
            start_operation="patchWidget", job_id_path="$.widget_id",
            poll=AsyncJobPollDef(operation="getWidget", path={"widget_id": "{id}"}),
            status_path="$.status", success_statuses=["done"],
        )],
    })
    project = replace(project, qa_config=qa_config)

    plan = build_plan(project, "local", enforce_coverage=False)
    [job_start] = [test for test in plan.tests if test.rule == "G16"]

    assert not job_start.blocked, job_start.blocked_reason
    assert "async_job is generated from a configured resource" in job_start.metadata["mutation_policy"]


def test_cleanup_on_a_single_operation_case_is_rejected_instead_of_silently_ignored():
    from pydantic import ValidationError

    from vqa.config import CaseDef, CleanupDef, ExpectBlock

    with pytest.raises(ValidationError, match="only supported on a `workflow` case"):
        CaseDef(
            name="creates", operation="createWidget", expect=ExpectBlock(status=201),
            cleanup=CleanupDef(operation="deleteWidget", path={"widget_id": "{id}"}),
        )


# -- the gate judges the method actually sent --------------------------------


def _project_with_opt_in(**opt_in):
    project = load_qa_project(SAMPLE_PROJECT)
    qa_config = project.qa_config.model_copy(update=opt_in)
    return replace(project, qa_config=qa_config)


def test_a_mutating_method_probe_on_a_get_operation_is_blocked_in_a_read_only_run():
    from vqa.config import MethodEnforcementDef

    project = _project_with_opt_in()
    project = replace(project, qa_config=project.qa_config.model_copy(update={
        "method_enforcement": [MethodEnforcementDef(operation="getWidget", method="DELETE")],
    }))

    normal = next(t for t in build_plan(project, "local", enforce_coverage=False).tests if t.rule == "G20")
    read_only = next(
        t for t in build_plan(project, "local", enforce_coverage=False, read_only=True).tests if t.rule == "G20"
    )

    assert not normal.blocked and "method-enforcement probe" in normal.metadata["mutation_policy"]
    assert read_only.blocked and "read-only" in read_only.blocked_reason


def test_a_get_method_probe_is_not_treated_as_a_write_in_a_read_only_run():
    from vqa.config import MethodEnforcementDef

    project = _project_with_opt_in()
    project = replace(project, qa_config=project.qa_config.model_copy(update={
        "method_enforcement": [MethodEnforcementDef(operation="createWidget", method="GET")],
    }))

    [probe] = [t for t in build_plan(project, "local", enforce_coverage=False, read_only=True).tests if t.rule == "G20"]

    assert not probe.blocked


# -- cost-sensitive operations --------------------------------------------


def _project_with_cost_sensitive_createwidget():
    from vqa.config import CostSensitiveOperationDef

    project = load_qa_project(SAMPLE_PROJECT)
    return replace(project, qa_config=project.qa_config.model_copy(update={
        "cost_sensitive_operations": [
            CostSensitiveOperationDef(operation_id="createWidget", reason="calls a paid model"),
        ],
    }))


def test_cost_sensitive_operation_blocks_even_though_resources_yaml_owns_it():
    # SAMPLE_PROJECT's resources.yaml owns createWidget (created_by + cleanup),
    # so without the cost flag its happy path runs. The flag must win anyway.
    project = _project_with_cost_sensitive_createwidget()
    plan = build_plan(project, "local", enforce_coverage=False)

    create_tests = [test for test in plan.tests if test.operation_id == "createWidget"]
    assert create_tests
    assert all(test.blocked for test in create_tests)
    assert all("cost-sensitive" in (test.blocked_reason or "") for test in create_tests)
    assert all(test.metadata.get("blocked_category") == "policy_excluded" for test in create_tests)


def test_cost_sensitive_operation_overrides_an_authored_single_case():
    from vqa.config import CaseDef, ExpectBlock, LoadedCases

    project = _project_with_cost_sensitive_createwidget()
    case = CaseDef(name="named write", operation="createWidget", expect=ExpectBlock(status=201))
    project = replace(project, cases=LoadedCases(by_file={"authored.yaml": [case]}))

    [test] = _declared(build_plan(project, "local", enforce_coverage=False)).values()

    # Ordinarily an authored single-operation case is allowed to run with no
    # cleanup policy at all (see test_explicitly_named_authored_write_runs_
    # without_resources_and_records_its_policy above) -- cost-sensitivity is
    # the one thing that still overrides even a human's explicit review.
    assert test.blocked
    assert "cost-sensitive" in test.blocked_reason
    assert test.metadata.get("blocked_category") == "policy_excluded"


def test_blocked_reasons_are_categorized_for_the_report():
    project = replace(load_qa_project(SAMPLE_PROJECT), resources=ResourcesConfig())
    plan = build_plan(project, "local", enforce_coverage=False)

    blocked = [test for test in plan.tests if test.blocked]
    assert blocked
    categories = {test.metadata.get("blocked_category") for test in blocked}
    # Every Blocked test gets a category; nothing is left uncategorized.
    assert None not in categories
    assert categories <= {"quick_fix", "needs_decision", "policy_excluded"}
