"""`qa review-fixtures`: preview, then explicitly accept, fixture proposals.

Reviewing is read-only and offline: nothing is sent and no file changes.
``accept_proposals`` is the ONLY code path that writes ``resources.yaml``; it
writes entries solely for the proposals a person names, refuses incomplete or
low-confidence ones, never overwrites an existing resource, validates the
merged result by loading the whole project first, and replaces the file
atomically.
"""

from __future__ import annotations

import copy
import difflib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

from .atomic_io import write_text_atomic
from .baseline import build_baseline
from .baseline.qa_data import load_qa_data
from .config import ResourcesConfig, load_qa_project
from .config.errors import ConfigValidationError
from .execution.redact import redact_request, scrub_deep
from .execution.request_exec import merge_body
from .plan import build_plan
from .plan.fixture_proposals import FixtureProposal, fixture_document, suggest_fixtures

RESOURCES_FILE = "resources.yaml"
_ID = "<id>"


@dataclass
class ProposalReview:
    name: str
    proposal_id: str
    confidence: str
    warnings: tuple[str, ...]
    active: bool
    active_matches: bool
    accept_blockers: list[str]
    id_path: str
    requests: dict[str, dict[str, Any]]
    dependencies: list[dict[str, str]]
    gate: list[dict[str, Any]]
    records_per_run: int
    summary: str

    def to_json_dict(self) -> dict[str, Any]:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in self.__dict__.items()}


@dataclass
class FixtureReview:
    environment: str
    proposals: list[ProposalReview] = field(default_factory=list)

    def to_json_dict(self) -> dict[str, Any]:
        return {"environment": self.environment, "proposals": [p.to_json_dict() for p in self.proposals]}

    def render(self) -> str:
        if not self.proposals:
            return "No fixture proposals: the contract has no high-confidence create -> read link."
        lines: list[str] = [f"Fixture proposals for environment {self.environment!r} (nothing was sent)"]
        for p in self.proposals:
            state = (
                "ACTIVE in resources.yaml" if p.active and p.active_matches else
                "name already used in resources.yaml with a DIFFERENT definition" if p.active else
                "not active"
            )
            lines += ["", f"== {p.name} [{p.proposal_id}] confidence={p.confidence}; {state}"]
            lines.append(f"   response id path: {p.id_path}")
            for label, request in p.requests.items():
                lines.append(f"   {label}: {request['method']} {request['path']}")
                for key in ("query", "headers", "body"):
                    if request.get(key):
                        lines.append(f"      {key}: {json.dumps(request[key], sort_keys=True, default=str)}")
            for dependency in p.dependencies:
                lines.append(
                    f"   dependency {dependency['operation']} {dependency['field']}: "
                    f"{dependency['message']}"
                )
            for item in p.gate:
                verdict = "BLOCKED" if item["blocked"] else "allowed"
                lines.append(f"   gate {item['test_id']} ({item['rule']}): {verdict} - {item['policy']}")
            for warning in p.warnings:
                lines.append(f"   warning: {warning}")
            for blocker in p.accept_blockers:
                lines.append(f"   cannot be accepted: {blocker}")
            lines.append(f"   {p.summary}")
        return "\n".join(lines)


def _request_preview(operation: Any, baseline: Any, definition: Optional[dict[str, Any]], headers: dict[str, str],
                     sensitive: list[str], secret_values: set[str]) -> dict[str, Any]:
    definition = definition or {}
    path = {**baseline.path, **definition.get("path", {})}
    request = {
        "path": path,
        "query": {**baseline.query, **definition.get("query", {})},
        "headers": {**headers, **baseline.headers},
        "body": merge_body(baseline.body, definition["body"]) if definition.get("body") else baseline.body,
    }
    request = redact_request(request, sensitive)
    # redact_request only catches a secret sitting under a recognized
    # sensitive field NAME. A resolved ${secret:NAME} value can land under
    # any header/body field this project happens to use (e.g. a custom
    # "X-Tenant-Secret" header or a QA-data body field) -- scrub by the
    # actual value too, so a real secret never reaches this preview/report.
    request = scrub_deep(request, secret_values)
    rendered = operation.path
    for name, value in path.items():
        rendered = rendered.replace("{" + name + "}", str(value).replace("{id}", _ID))
    return {
        "operation": operation.operation_id, "method": operation.method, "path": rendered,
        "query": request["query"], "headers": request["headers"], "body": request["body"],
        **({"blocked": baseline.blocked_reason} if baseline.blocked else {}),
    }


def _trial_resources(base: ResourcesConfig, proposal: FixtureProposal) -> Optional[ResourcesConfig]:
    if proposal.cleanup_operation is None:
        return None
    merged = base.model_dump(mode="python", exclude_none=True)
    document = fixture_document((proposal,))
    for section in ("resources", "fixtures", "bind"):
        merged.setdefault(section, {})
        for key, value in document[section].items():
            if key in merged[section] and isinstance(value, dict) and isinstance(merged[section][key], dict):
                merged[section][key] = {**merged[section][key], **value}
            else:
                merged[section].setdefault(key, value)
    return ResourcesConfig.model_validate(merged)


def _blockers(proposal: FixtureProposal) -> list[str]:
    reasons = []
    if proposal.cleanup_operation is None:
        reasons.append("REVIEW_REQUIRED: no single DELETE cleanup operation was found")
    if proposal.low_confidence_reason is not None:
        # An even more explicit blocker than the generic "confidence is low"
        # below: this entry is a best-effort guess (Part 2 of the
        # client-settable-id fix), never auto-usable until a human corrects
        # or confirms it.
        reasons.append(f"UNREVIEWED (low confidence) draft: {proposal.low_confidence_reason}")
    elif proposal.confidence == "low":
        reasons.append("confidence is low")
    return reasons


def _dependency_diagnostics(project: Any, proposal: FixtureProposal) -> list[dict[str, str]]:
    """Explain each exact item-ID dependency without guessing broader links."""
    field = f"path.{proposal.path_parameter}"
    diagnostics: list[dict[str, str]] = []
    for operation_id in proposal.reusable_operations or (proposal.read_operation,):
        bound = project.resources.resolve_binding(operation_id, field)
        if bound == proposal.name:
            message = f"reuses resource {proposal.name!r} (already bound)"
            state = "already_bound"
        elif bound is not None:
            message = (
                f"needs resource {proposal.name!r}, but resources.yaml binds it to "
                f"{bound!r}; review the conflict before reuse"
            )
            state = "conflicting_binding"
        else:
            message = (
                f"missing ID for resource {proposal.name!r}; accepting this proposal will bind "
                f"{field} to the fixture"
            )
            state = "missing_fixture"
        diagnostics.append({
            "operation": operation_id, "field": field, "resource": proposal.name,
            "state": state, "message": message,
        })
    return diagnostics


def review_fixtures(project_dir: Path | str, environment: Optional[str] = None) -> FixtureReview:
    project = load_qa_project(project_dir, allow_unresolved_secrets=True)
    environment = environment or next(iter(project.qa_config.environments))
    env_headers = dict(project.qa_config.environments[environment].headers or {})
    sensitive = project.qa_config.sensitive_fields
    secret_values = set(project.secret_values)
    qa_data = load_qa_data(project.project_dir, environment)
    review = FixtureReview(environment)

    for proposal in suggest_fixtures(project.contract):
        existing = project.resources.resources.get(proposal.name)
        document = fixture_document((proposal,))["resources"][proposal.name]
        trial = _trial_resources(project.resources, proposal)
        resources = trial or project.resources
        contract = project.contract
        read_def = {"path": {proposal.path_parameter: _ID}}

        requests: dict[str, dict[str, Any]] = {}
        create_def = (
            {"body": {proposal.generated_id_field: f"<generated:{proposal.generated_id_kind}>"}}
            if proposal.generated_id_field is not None else None
        )
        specs = [("create", proposal.create_operation, create_def)]
        specs.append(("read", proposal.read_operation, read_def))
        if proposal.update_proven:
            specs.append(("update", proposal.update_operation, {
                "path": read_def["path"], "body": {proposal.update_field: "vqa-updated"},
            }))
        if proposal.cleanup_operation:
            specs.append(("cleanup", proposal.cleanup_operation, read_def))
        for label, operation_id, definition in specs:
            operation = contract.get(operation_id)
            requests[label] = _request_preview(
                operation, build_baseline(operation, qa_data, resources), definition, env_headers, sensitive,
                secret_values,
            )

        dependencies = _dependency_diagnostics(project, proposal)

        gate: list[dict[str, Any]] = []
        records = 0
        extra_warnings: list[str] = []
        if trial is not None:
            try:
                plan = build_plan(
                    replace(project, resources=trial), environment, enforce_coverage=False,
                )
            except Exception as exc:  # a preview must never crash the review
                extra_warnings.append(f"plan preview failed: {type(exc).__name__}: {exc}")
            else:
                marker = f"<fixture:{proposal.name}>"
                for test in plan.tests:
                    is_create = test.operation_id == proposal.create_operation and test.rule == "G1"
                    is_lifecycle = test.metadata.get("resource_name") == proposal.name
                    uses_fixture = marker in json.dumps(test.request, default=str)
                    if not (is_create or is_lifecycle or uses_fixture):
                        continue
                    if not test.blocked:
                        records += 1
                    if is_create or is_lifecycle:
                        gate.append({
                            "test_id": test.test_id, "rule": test.rule, "blocked": bool(test.blocked),
                            "policy": test.metadata.get("mutation_policy") or test.blocked_reason or "no mutation gate applies",
                        })
        summary = (
            f"this will create and delete {records} record(s) per run "
            "(plus any create probe the API wrongly accepts)"
            if trial is not None else "no cleanup operation: a run would create records it cannot delete"
        )
        review.proposals.append(ProposalReview(
            name=proposal.name, proposal_id=proposal.proposal_id, confidence=proposal.confidence,
            warnings=(*proposal.warnings, *extra_warnings),
            active=existing is not None,
            active_matches=existing is not None and existing.model_dump(mode="python", exclude_none=True)
            == ResourcesConfig.model_validate({"resources": {proposal.name: document}}).resources[proposal.name]
            .model_dump(mode="python", exclude_none=True),
            accept_blockers=_blockers(proposal),
            id_path=document["id"],
            requests=requests, dependencies=dependencies, gate=gate, records_per_run=records, summary=summary,
        ))
    return review


@dataclass
class AcceptResult:
    accepted: list[str] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)
    diff: str = ""
    wrote: bool = False
    dry_run: bool = True
    backup: Optional[Path] = None
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None and not self.refused


def _has_comments(text: str) -> bool:
    return any(line.lstrip().startswith("#") or " #" in line for line in text.splitlines())


def _copy_for_validation(project_dir: Path, destination: Path) -> None:
    ignore = shutil.ignore_patterns("runs", ".git", ".venv", "node_modules", "__pycache__", "*.xlsx")
    shutil.copytree(project_dir, destination, ignore=ignore, dirs_exist_ok=True)


def accept_proposals(
    project_dir: Path | str, names: list[str] | tuple[str, ...], *, dry_run: bool = True,
) -> AcceptResult:
    """Write ACTIVE resources.yaml entries for the named proposals only.

    All-or-nothing: if any name is refused, nothing is written.  ``names``
    take a resource name or a proposal id."""
    project_dir = Path(project_dir).resolve()
    result = AcceptResult(dry_run=dry_run)
    if not names:
        result.error = "no proposal named: pass the resource name(s) to accept"
        return result

    project = load_qa_project(project_dir, allow_unresolved_secrets=True)
    by_key: dict[str, FixtureProposal] = {}
    for proposal in suggest_fixtures(project.contract):
        by_key[proposal.name] = proposal
        by_key[proposal.proposal_id] = proposal

    path = project_dir / RESOURCES_FILE
    original_text = path.read_text(encoding="utf-8") if path.is_file() else ""
    raw = yaml.safe_load(original_text) if original_text.strip() else {}
    if not isinstance(raw, dict):
        result.error = f"{RESOURCES_FILE} is not a YAML mapping; fix it first"
        return result
    merged = copy.deepcopy(raw)
    for section in ("resources", "fixtures", "bind"):
        merged.setdefault(section, {})
        if not isinstance(merged[section], dict):
            result.error = f"{RESOURCES_FILE}: {section!r} is not a mapping; fix it first"
            return result

    chosen: list[FixtureProposal] = []
    for name in names:
        proposal = by_key.get(name)
        if proposal is None:
            result.refused[name] = "no such proposal; run review-fixtures to list them"
            continue
        if proposal.name in {p.name for p in chosen}:
            continue
        blockers = _blockers(proposal)
        if blockers:
            result.refused[name] = "; ".join(blockers)
            continue
        if proposal.name in merged["resources"]:
            result.refused[name] = f"conflict: resource {proposal.name!r} already exists in {RESOURCES_FILE}; it is never overwritten"
            continue
        if proposal.name in merged["fixtures"]:
            result.refused[name] = f"conflict: fixture {proposal.name!r} already exists in {RESOURCES_FILE}"
            continue
        wanted_key = f"path.{proposal.path_parameter}"
        bind_operations = proposal.reusable_operations or (proposal.read_operation,)
        bind_conflict = None
        for operation_id in bind_operations:
            existing_bind = merged["bind"].get(operation_id)
            if isinstance(existing_bind, dict) and wanted_key in existing_bind:
                bind_conflict = f"conflict: bind for {operation_id} {wanted_key} already exists"
                break
            if existing_bind is not None and not isinstance(existing_bind, dict):
                bind_conflict = f"conflict: bind for {operation_id} has an unsupported shape"
                break
        if bind_conflict:
            result.refused[name] = bind_conflict
            continue
        chosen.append(proposal)
    if result.refused:
        return result

    document = fixture_document(tuple(chosen))
    for section in ("resources", "fixtures"):
        merged[section].update(document[section])
    for operation_id, binding in document["bind"].items():
        merged["bind"][operation_id] = {**(merged["bind"].get(operation_id) or {}), **binding}
    # Do not introduce empty sections the author never had.
    for section in ("fixtures", "bind"):
        if not merged[section] and section not in raw:
            del merged[section]

    new_text = yaml.safe_dump(merged, sort_keys=False, allow_unicode=True)
    result.accepted = [p.name for p in chosen]
    result.diff = "".join(difflib.unified_diff(
        original_text.splitlines(keepends=True), new_text.splitlines(keepends=True),
        fromfile=f"a/{RESOURCES_FILE}", tofile=f"b/{RESOURCES_FILE}",
    ))

    # Validate the merged result as a whole project BEFORE touching the original.
    with tempfile.TemporaryDirectory(prefix="vqa-accept-") as scratch:
        trial_dir = Path(scratch) / "project"
        _copy_for_validation(project_dir, trial_dir)
        (trial_dir / RESOURCES_FILE).write_text(new_text, encoding="utf-8")
        try:
            load_qa_project(trial_dir, allow_unresolved_secrets=True)
        except ConfigValidationError as exc:
            result.error = "the merged resources.yaml does not validate; nothing was written:\n" + str(exc)
            result.accepted = []
            return result
        except Exception as exc:
            result.error = f"the merged resources.yaml could not be validated ({type(exc).__name__}: {exc}); nothing was written"
            result.accepted = []
            return result

    if dry_run:
        return result

    if original_text and _has_comments(original_text):
        # PyYAML drops comments: keep the author's file recoverable.
        n = 1
        while (backup := path.with_name(f"{RESOURCES_FILE}.bak-{n}")).exists():
            n += 1
        backup.write_text(original_text, encoding="utf-8", newline="")
        result.backup = backup
    write_text_atomic(path, new_text)
    result.wrote = True
    return result


__all__ = ["AcceptResult", "FixtureReview", "ProposalReview", "accept_proposals", "review_fixtures"]
