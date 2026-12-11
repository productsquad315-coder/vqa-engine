"""Emergency cleanup: a manifest of what a run failed to remove, and a retry.

``cleanup-required.json`` is derived ONLY from the run's own resource ledger,
so it lists resources this run is proven to have created.  ``retry_cleanup``
deletes exactly those ids, through the project's configured cleanup operation
for that exact resource -- never a wildcard, never an inferred endpoint.
Nothing is sent unless ``dry_run=False``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .atomic_io import write_json_atomic
from .config import load_qa_project
from .execution.ledger_journal import LEDGER_JOURNAL_NAME, REDACTED_ID, LedgerJournal, read_events
from .execution.request_exec import execute, render_path
from .execution.transport import Transport
from .resource_integrity import ResourceState, resource_states, write_integrity_files

CLEANUP_FILE_NAME = "cleanup-required.json"
CLEANUP_SCHEMA_VERSION = 1


def _substitute(value: Any, resource_id: Any) -> Any:
    if isinstance(value, dict):
        return {k: _substitute(v, resource_id) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute(v, resource_id) for v in value]
    if isinstance(value, str):
        return value.replace("{id}", str(resource_id))
    return value


def _fingerprint(url: Optional[str]) -> Optional[str]:
    return hashlib.sha256(url.encode("utf-8")).hexdigest() if url else None


def _request_spec(definition: Any, resource_id: Any, operation: Any) -> dict[str, Any]:
    return {
        "operation": definition.operation,
        "method": operation.method,
        "path_template": operation.path,
        "path": _substitute(definition.path, resource_id),
        "query": _substitute(definition.query, resource_id),
        "body": _substitute(definition.body, resource_id) or None,
    }


def _write_json_atomic(path: Path, payload: Any) -> None:
    write_json_atomic(path, payload)


def _entry(state: ResourceState, project: Any) -> Optional[dict[str, Any]]:
    definition = project.resources.resources.get(state.resource_name)
    if definition is None:
        return {
            "ref": state.ref, "resource": state.resource_name, "id": state.resource_id,
            "created_by": state.operation_id, "created_at": state.created_at,
            "reason": state.last_error or "never cleaned up",
            "cleanup": None, "read": None, "absent_status": None,
        }
    cleanup_op = project.contract.get(definition.cleanup.operation)
    read = None
    if definition.read is not None:
        read = _request_spec(definition.read, state.resource_id, project.contract.get(definition.read.operation))
    if state.readable:
        reason = state.last_error or "still readable after deletion"
    else:
        reason = state.last_error or "created by this run and never cleaned up"
    return {
        "ref": state.ref, "resource": state.resource_name, "id": state.resource_id,
        "created_by": state.operation_id, "created_at": state.created_at, "test_id": state.test_id,
        "reason": reason,
        "cleanup": _request_spec(definition.cleanup, state.resource_id, cleanup_op),
        "read": read,
        "absent_status": definition.lifecycle.not_found_status if definition.lifecycle else None,
        **({"id_redacted": True} if state.id_redacted else {}),
    }


def build_cleanup_manifest(run_dir: Path | str, project: Any, environment: str) -> Optional[dict[str, Any]]:
    """The manifest for what the ledger proves is still present; None if nothing is."""
    run_dir = Path(run_dir)
    states = resource_states(read_events(run_dir / LEDGER_JOURNAL_NAME))
    outstanding = [s for s in states if s.orphan]
    unidentified = [s for s in states if s.resource_id is None]
    if not outstanding and not unidentified:
        return None
    url = project.qa_config.environments[environment].url
    return {
        "schema_version": CLEANUP_SCHEMA_VERSION,
        "environment": environment,
        "target_fingerprint": _fingerprint(url),
        "run": run_dir.name,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "resources": [_entry(s, project) for s in outstanding],
        # Created, but the response exposed no id: nothing here can be deleted
        # automatically; a human must find these.
        "unidentified": [
            {"resource": s.resource_name, "created_by": s.operation_id, "created_at": s.created_at,
             "test_id": s.test_id, "reason": s.last_error or "no cleanup id recorded"}
            for s in unidentified
        ],
    }


def write_cleanup_manifest(run_dir: Path | str, project: Any, environment: str) -> Optional[Path]:
    manifest = build_cleanup_manifest(run_dir, project, environment)
    if manifest is None:
        return None
    path = Path(run_dir) / CLEANUP_FILE_NAME
    _write_json_atomic(path, manifest)
    return path


@dataclass
class CleanupAction:
    ref: str
    resource: str
    id: Optional[str]
    request: Optional[str]  # "DELETE /pet/123"
    outcome: str  # planned | deleted | already_gone | failed | skipped
    detail: str = ""


@dataclass
class CleanupReport:
    dry_run: bool
    refused: Optional[str] = None
    actions: list[CleanupAction] = field(default_factory=list)
    remaining: int = 0

    @property
    def ok(self) -> bool:
        return self.refused is None and all(a.outcome in {"planned", "deleted", "already_gone"} for a in self.actions)

    def render(self) -> str:
        lines = [f"cleanup ({'dry run' if self.dry_run else 'executed'})"]
        if self.refused:
            lines.append(f"REFUSED: {self.refused}")
        for a in self.actions:
            lines.append(f"  {a.outcome:<12} {a.resource}={a.id}  {a.request or ''}  {a.detail}".rstrip())
        lines.append(f"remaining: {self.remaining}")
        return "\n".join(lines)


def _load_manifest(run_dir: Path, project: Any, environment: Optional[str]) -> tuple[Optional[dict], Optional[str]]:
    path = run_dir / CLEANUP_FILE_NAME
    if path.is_file():
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return None, f"cannot read {CLEANUP_FILE_NAME}: {exc}"
        if manifest.get("schema_version") != CLEANUP_SCHEMA_VERSION:
            return None, f"unsupported {CLEANUP_FILE_NAME} schema version"
        return manifest, None
    if (run_dir / LEDGER_JOURNAL_NAME).is_file():
        # The process died before the manifest was written: rebuild it from the ledger.
        env = environment or next(iter(project.qa_config.environments))
        return build_cleanup_manifest(run_dir, project, env) or {"resources": [], "environment": env}, None
    return None, f"no {CLEANUP_FILE_NAME} or {LEDGER_JOURNAL_NAME} in {run_dir}"


def retry_cleanup(
    run_dir: Path | str,
    project_dir: Path | str,
    *,
    environment: Optional[str] = None,
    dry_run: bool = True,
    allow_environment_mismatch: bool = False,
) -> CleanupReport:
    run_dir = Path(run_dir)
    project = load_qa_project(project_dir)
    manifest, error = _load_manifest(run_dir, project, environment)
    if manifest is None:
        return CleanupReport(dry_run, refused=error)

    environment = environment or manifest.get("environment") or next(iter(project.qa_config.environments))
    if environment not in project.qa_config.environments:
        return CleanupReport(dry_run, refused=f"environment {environment!r} is not defined in qa.yaml")
    env_config = project.qa_config.environments[environment]
    if not allow_environment_mismatch:
        if manifest.get("environment") not in (None, environment):
            return CleanupReport(
                dry_run, refused=f"manifest was recorded against environment {manifest['environment']!r}, "
                f"not {environment!r}; pass allow_environment_mismatch to override",
            )
        recorded = manifest.get("target_fingerprint")
        if recorded and recorded != _fingerprint(env_config.url):
            return CleanupReport(
                dry_run, refused="the target URL of this environment differs from the one the run used "
                "(fingerprint mismatch); pass allow_environment_mismatch to override",
            )

    listed = [e for e in manifest.get("resources", []) if isinstance(e, dict)]
    report = CleanupReport(dry_run)
    plans: list[tuple[dict, Any, Any, Optional[CleanupAction]]] = []
    for entry in listed:
        action = CleanupAction(entry.get("ref", ""), entry.get("resource", "?"), entry.get("id"), None, "planned")
        definition = project.resources.resources.get(entry.get("resource"))
        resource_id = entry.get("id")
        if definition is None:
            action.outcome, action.detail = "skipped", "resource is no longer configured in resources.yaml"
        elif resource_id in (None, "", REDACTED_ID):
            action.outcome, action.detail = "skipped", "the recorded id is missing or redacted"
        elif (entry.get("cleanup") or {}).get("operation") != definition.cleanup.operation:
            action.outcome, action.detail = "skipped", "the configured cleanup operation changed since the run"
        else:
            op = project.contract.get(definition.cleanup.operation)
            action.request = f"{op.method} {op.path}"
            try:
                action.request = f"{op.method} " + render_path(
                    op.path, _substitute(definition.cleanup.path, resource_id), op.path_parameters
                )
            except Exception:
                pass
        plans.append((entry, definition, resource_id, action))
        report.actions.append(action)

    if dry_run:
        report.remaining = len(listed)
        return report

    journal = LedgerJournal(run_dir / LEDGER_JOURNAL_NAME, secrets=project.secret_values.values())
    journal.test_id = "qa cleanup"
    still_there: list[dict] = []
    with Transport(env_config.url) as transport:
        for entry, definition, resource_id, action in plans:
            if action.outcome != "planned":
                still_there.append(entry)
                continue
            fields = dict(ref=action.ref, resource_name=action.resource, resource_id=resource_id, via="qa cleanup")
            op = project.contract.get(definition.cleanup.operation)
            journal.emit("cleanup_attempted", operation_id=op.operation_id, **fields)
            absent = definition.lifecycle.not_found_status if definition.lifecycle else None
            try:
                response = execute(transport, op, {
                    "path": _substitute(definition.cleanup.path, resource_id),
                    "query": _substitute(definition.cleanup.query, resource_id),
                    "headers": dict(env_config.headers or {}),
                    "body": _substitute(definition.cleanup.body, resource_id) or None,
                })
            except Exception as exc:
                action.outcome, action.detail = "failed", f"{type(exc).__name__}: {exc}"
                journal.emit("cleanup_failed", operation_id=op.operation_id, reason=action.detail, **fields)
                still_there.append(entry)
                continue
            if 200 <= response.status < 300:
                action.outcome = "deleted"
            elif absent is not None and response.status == absent:
                action.outcome, action.detail = "already_gone", f"HTTP {response.status} is this resource's declared absent status"
            else:
                action.outcome, action.detail = "failed", f"cleanup returned HTTP {response.status}"
                journal.emit("cleanup_failed", operation_id=op.operation_id, status=response.status,
                             reason=action.detail, **fields)
                still_there.append(entry)
                continue
            journal.emit("cleanup_succeeded", operation_id=op.operation_id, status=response.status, **fields)
            if definition.read is not None:
                read_op = project.contract.get(definition.read.operation)
                try:
                    read_response = execute(transport, read_op, {
                        "path": _substitute(definition.read.path, resource_id),
                        "query": _substitute(definition.read.query, resource_id),
                        "headers": dict(env_config.headers or {}),
                        "body": _substitute(definition.read.body, resource_id) or None,
                    })
                except Exception:
                    read_response = None
                if read_response is not None:
                    read_fields = dict(operation_id=read_op.operation_id, status=read_response.status, **fields)
                    if 200 <= read_response.status < 300:
                        action.outcome = "failed"
                        action.detail = f"still readable after deletion (HTTP {read_response.status})"
                        journal.emit("still_readable", reason=action.detail, **read_fields)
                        still_there.append(entry)
                    elif absent is None or read_response.status == absent:
                        journal.emit("absent_verified", **read_fields)

    remaining = dict(manifest)
    remaining["resources"] = still_there
    remaining["generated_at"] = datetime.now(timezone.utc).isoformat()
    remaining["complete"] = not still_there and not manifest.get("unidentified")
    _write_json_atomic(run_dir / CLEANUP_FILE_NAME, remaining)
    write_integrity_files(run_dir)
    from .run_bundle import refresh_manifest_entries

    refresh_manifest_entries(run_dir, [
        LEDGER_JOURNAL_NAME, CLEANUP_FILE_NAME, "resource-ledger.json", "resource-integrity.json",
    ])
    report.remaining = len(still_there)
    return report
