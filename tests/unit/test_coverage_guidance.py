from types import SimpleNamespace

from vqa.config import QAConfig, ResourcesConfig
from vqa.contract import ContractModel, Operation, Parameter, ResponseSpec
import pytest

from vqa.plan.coverage import RequiredCoverageGuidanceError, check_required_coverage_guidance, find_coverage_guidance
from vqa.plan.model import Plan
from vqa.rules.model import TestDefinition as PlanTestDefinition


def _test(operation_id: str, rule: str = "G1") -> PlanTestDefinition:
    return PlanTestDefinition(f"{operation_id}.{rule}", operation_id, rule, {}, 200)


def test_guidance_detects_only_evidence_backed_api_patterns():
    operation = Operation(
        "listJobs",
        "GET",
        "/jobs",
        parameters=(Parameter("page", "query", False), Parameter("sort", "query", False)),
        responses={"200": ResponseSpec("200"), "202": ResponseSpec("202"), "429": ResponseSpec("429")},
    )
    project = SimpleNamespace(
        contract=ContractModel("", (operation,)),
        qa_config=QAConfig.model_validate({"environments": {"local": {}}}),
        resources=ResourcesConfig(),
    )

    categories = {item.category for item in find_coverage_guidance(project, Plan(tests=[_test("listJobs")]))}

    assert {"negative_input", "async_job", "rate_limit", "pagination", "collection_invariant"} <= categories


def test_configured_behavior_is_not_suggested_again():
    operation = Operation(
        "listJobs",
        "GET",
        "/jobs",
        parameters=(Parameter("page", "query", False),),
        responses={"200": ResponseSpec("200"), "202": ResponseSpec("202"), "429": ResponseSpec("429")},
    )
    qa_config = QAConfig.model_validate(
        {
            "environments": {"local": {}},
            "pagination": [{"operation": "listJobs", "page_parameter": "page"}],
            "async_jobs": [{
                "start_operation": "listJobs",
                "job_id_path": "$.id",
                "poll": {"operation": "getJob"},
                "status_path": "$.status",
                "success_statuses": ["done"],
            }],
            "rate_limits": [{"operation": "listJobs"}],
        }
    )
    project = SimpleNamespace(
        contract=ContractModel("", (operation,)),
        qa_config=qa_config,
        resources=ResourcesConfig(),
    )

    categories = {item.category for item in find_coverage_guidance(project, Plan(tests=[_test("listJobs")]))}

    assert "pagination" not in categories
    assert "async_job" not in categories
    assert "rate_limit" not in categories


def test_required_guidance_is_opt_in_and_blocks_only_named_categories():
    operation = Operation(
        "startExport", "POST", "/exports", responses={"202": ResponseSpec("202")},
    )
    project = SimpleNamespace(
        contract=ContractModel("", (operation,)),
        qa_config=QAConfig.model_validate({
            "environments": {"local": {}},
            "coverage_guidance_required": ["async_job"],
        }),
        resources=ResourcesConfig(),
    )
    plan = Plan(tests=[_test("startExport")])

    with pytest.raises(RequiredCoverageGuidanceError, match=r"startExport \[async_job\]"):
        check_required_coverage_guidance(project, plan)

    project.qa_config.coverage_guidance_required = ["rate_limit"]
    check_required_coverage_guidance(project, plan)


def test_required_guidance_categories_must_be_unique():
    with pytest.raises(Exception, match="must not list"):
        QAConfig.model_validate({
            "environments": {"local": {}},
            "coverage_guidance_required": ["async_job", "async_job"],
        })
