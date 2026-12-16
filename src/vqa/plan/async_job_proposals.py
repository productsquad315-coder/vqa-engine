"""Conservative, offline async-job (submit -> poll) suggestions from a contract.

The output of this module is a review artifact, same spirit as
``plan/fixture_proposals.py``. It is never merged into the active project
configuration (``qa.yaml``) and none of the inferred operations are called.
Govi Testing Engine's own "no randomness anywhere" rule means this module never guesses a
terminal status value -- ``success_statuses``/``failure_statuses`` are always
left as an explicit placeholder for a human to fill in.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import yaml

from ..contract.model import ContractModel, Operation

_START_STATUSES = {"201", "202"}
_ID_NAME_RE = re.compile(r"id|job|name", re.IGNORECASE)
_STATUS_NAME_RE = re.compile(r"status", re.IGNORECASE)

TODO_STATUS = "TODO_FILL_IN_REAL_STATUS_VALUE"


@dataclass(frozen=True)
class AsyncJobProposal:
    start_operation: str
    job_id_path: str
    poll_operation: str
    poll_path_parameter: str
    status_path: str

    @property
    def proposal_id(self) -> str:
        return f"{self.start_operation}->{self.poll_operation}"


@dataclass(frozen=True)
class RejectedAsyncCandidate:
    start_operation: str
    reason: str


@dataclass(frozen=True)
class AsyncJobSuggestionReport:
    proposals: tuple[AsyncJobProposal, ...]
    rejections: tuple[RejectedAsyncCandidate, ...]


def _json_object_properties(schema: object) -> dict:
    if isinstance(schema, dict) and schema.get("type") == "object" and isinstance(schema.get("properties"), dict):
        return schema["properties"]
    return {}


def _path_prefix(path: str) -> str:
    """The leading static path segment(s), used as a weak relatedness signal
    when two operations share no tag -- e.g. both under ``/widgets/...``."""
    segments = [s for s in path.split("/") if s and not s.startswith("{")]
    return "/".join(segments[:2])


def _related(start: Operation, poll: Operation) -> bool:
    if set(start.tags) & set(poll.tags):
        return True
    return bool(_path_prefix(start.path)) and _path_prefix(start.path) == _path_prefix(poll.path)


def _start_candidates(contract: ContractModel) -> list[Operation]:
    return [
        op for op in contract.operations
        if op.method in {"POST", "PUT"} and set(op.success_statuses) & _START_STATUSES
    ]


def _poll_candidates(contract: ContractModel, start: Operation) -> list[tuple[Operation, str]]:
    """(poll operation, its matched id-shaped path parameter name), related to `start`."""
    matches = []
    for op in contract.operations:
        if op.method != "GET" or not _related(start, op):
            continue
        for parameter in op.path_parameters:
            if parameter.required and _ID_NAME_RE.search(parameter.name):
                matches.append((op, parameter.name))
                break
    return matches


def _guess_job_id_path(start: Operation) -> str | None:
    for status in sorted(set(start.success_statuses) & _START_STATUSES):
        response = start.responses.get(status)
        if response is None or response.content_type != "application/json":
            continue
        properties = _json_object_properties(response.schema)
        for field_name in properties:
            if _ID_NAME_RE.search(field_name):
                return f"$.{field_name}"
    return None


def _guess_status_path(poll: Operation) -> str | None:
    for status in poll.success_statuses:
        response = poll.responses.get(status)
        if response is None or response.content_type != "application/json":
            continue
        properties = _json_object_properties(response.schema)
        for field_name in properties:
            if _STATUS_NAME_RE.search(field_name):
                return f"$.{field_name}"
    return None


def suggest_async_jobs_report(contract: ContractModel) -> AsyncJobSuggestionReport:
    proposals: list[AsyncJobProposal] = []
    rejections: list[RejectedAsyncCandidate] = []
    for start in _start_candidates(contract):
        job_id_path = _guess_job_id_path(start)
        if job_id_path is None:
            rejections.append(RejectedAsyncCandidate(
                start_operation=start.operation_id,
                reason="declares a 201/202 success response but no required JSON response field looks like an id/job/name",
            ))
            continue
        polls = _poll_candidates(contract, start)
        if not polls:
            rejections.append(RejectedAsyncCandidate(
                start_operation=start.operation_id,
                reason="no related GET (same tag or path prefix) with a required id/job/name-shaped path parameter was found",
            ))
            continue
        found_for_this_start = False
        for poll, path_parameter in polls:
            status_path = _guess_status_path(poll)
            if status_path is None:
                continue
            proposals.append(AsyncJobProposal(
                start_operation=start.operation_id,
                job_id_path=job_id_path,
                poll_operation=poll.operation_id,
                poll_path_parameter=path_parameter,
                status_path=status_path,
            ))
            found_for_this_start = True
        if not found_for_this_start:
            rejections.append(RejectedAsyncCandidate(
                start_operation=start.operation_id,
                reason=(
                    f"found {len(polls)} related GET candidate(s) with an id-shaped path parameter, but none "
                    "declares a success response with a field that looks like a status"
                ),
            ))
    return AsyncJobSuggestionReport(proposals=tuple(proposals), rejections=tuple(rejections))


def suggest_async_jobs(contract: ContractModel) -> tuple[AsyncJobProposal, ...]:
    return suggest_async_jobs_report(contract).proposals


def async_jobs_document(proposals: tuple[AsyncJobProposal, ...]) -> dict:
    return {
        "async_jobs": [
            {
                "start_operation": p.start_operation,
                "job_id_path": p.job_id_path,
                "poll": {
                    "operation": p.poll_operation,
                    "path": {p.poll_path_parameter: "${id}"},
                },
                "status_path": p.status_path,
                "success_statuses": [TODO_STATUS],
                "failure_statuses": [],
            }
            for p in proposals
        ]
    }


def render_async_jobs_draft(proposals: tuple[AsyncJobProposal, ...]) -> str:
    """Emit a human-review file which is never loaded or activated automatically."""
    document = async_jobs_document(proposals)
    header = (
        "# Govi Testing Engine offline async-job proposal. This file is never loaded automatically.\n"
        "# Every link is a guess from the contract's shape alone: a POST/PUT declaring\n"
        "# 201/202 paired with a related GET whose path takes an id/job/name-shaped parameter.\n"
        "# `success_statuses`/`failure_statuses` are NEVER guessed (Govi Testing Engine's own \"no randomness\"\n"
        "# rule) -- replace the TODO placeholder with the real terminal status value(s) this\n"
        "# API actually returns before copying an entry into qa.yaml's `async_jobs:` list.\n"
        "# REVIEW REQUIRED: verify job_id_path/status_path against a real response, and that\n"
        "# `poll` really is the status-check endpoint for what `start_operation` submitted.\n"
    )
    for p in proposals:
        header += f"# {p.proposal_id}: job_id_path={p.job_id_path!r}, status_path={p.status_path!r}\n"
    return header + yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
