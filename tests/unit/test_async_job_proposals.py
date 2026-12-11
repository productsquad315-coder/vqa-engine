"""Async-job suggestions must remain conservative and offline."""

import yaml

from vqa.contract.model import ContractModel, Operation, Parameter, ResponseSpec
from vqa.plan.async_job_proposals import (
    TODO_STATUS,
    render_async_jobs_draft,
    suggest_async_jobs,
    suggest_async_jobs_report,
)


def test_submit_and_poll_pair_is_proposed():
    submit = Operation(
        "submitPipeline", "POST", "/pipeline", tags=("Pipeline",),
        responses={"202": ResponseSpec("202", "application/json", {
            "type": "object",
            "properties": {"processing_job_name": {"type": "string"}},
            "required": ["processing_job_name"],
        })},
    )
    poll = Operation(
        "getPipelineJobStatus", "GET", "/pipeline/{processing_job_name}", tags=("Pipeline",),
        parameters=(Parameter("processing_job_name", "path", True, {"type": "string"}),),
        responses={"200": ResponseSpec("200", "application/json", {
            "type": "object",
            "properties": {"status": {"type": "string"}},
            "required": ["status"],
        })},
    )
    contract = ContractModel("reviewed.yaml", (submit, poll))

    proposals = suggest_async_jobs(contract)
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.start_operation == "submitPipeline"
    assert proposal.job_id_path == "$.processing_job_name"
    assert proposal.poll_operation == "getPipelineJobStatus"
    assert proposal.poll_path_parameter == "processing_job_name"
    assert proposal.status_path == "$.status"

    draft = render_async_jobs_draft(proposals)
    parsed = yaml.safe_load(draft)
    entry = parsed["async_jobs"][0]
    assert entry["start_operation"] == "submitPipeline"
    assert entry["job_id_path"] == "$.processing_job_name"
    assert entry["poll"] == {"operation": "getPipelineJobStatus", "path": {"processing_job_name": "${id}"}}
    assert entry["status_path"] == "$.status"
    # Never guessed -- always a placeholder a human must replace.
    assert entry["success_statuses"] == [TODO_STATUS]
    assert entry["failure_statuses"] == []


def test_no_related_poll_operation_proposes_nothing():
    submit = Operation(
        "submitPipeline", "POST", "/pipeline",
        responses={"202": ResponseSpec("202", "application/json", {
            "type": "object",
            "properties": {"processing_job_name": {"type": "string"}},
            "required": ["processing_job_name"],
        })},
    )
    # An unrelated GET (different tag, different path prefix, no id-shaped param).
    unrelated = Operation("health", "GET", "/health", responses={"200": ResponseSpec("200")})
    contract = ContractModel("reviewed.yaml", (submit, unrelated))

    report = suggest_async_jobs_report(contract)
    assert report.proposals == ()
    assert len(report.rejections) == 1
    assert report.rejections[0].start_operation == "submitPipeline"


def test_plain_200_only_operation_is_not_a_start_candidate():
    get_only = Operation("getWidget", "GET", "/widgets/{id}",
                          parameters=(Parameter("id", "path", True, {"type": "string"}),),
                          responses={"200": ResponseSpec("200")})
    normal_post = Operation("createWidget", "POST", "/widgets",
                             responses={"200": ResponseSpec("200", "application/json", {
                                 "type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"],
                             })})
    contract = ContractModel("reviewed.yaml", (get_only, normal_post))

    report = suggest_async_jobs_report(contract)
    assert report.proposals == ()
    assert report.rejections == ()
