"""Orchestrates `qa run`: plan -> execute (via pytest) -> results.json ->
Excel report, written into a fresh timestamped run folder.

`qa_run` is the M4-era building block: plan + execute + results.json only,
still used directly by tests that don't need a full run folder. `qa_run_full`
is the M7 daily-driver: it also renders the Excel tracker and lays out
runs/<date>_<time>_<username>_<environment>/ per the build doc's §7 layout.
"""

from __future__ import annotations

import getpass
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Optional

import pytest

from .atomic_io import AtomicWriteError, describe_os_error, write_json_atomic
from .cleanup import write_cleanup_manifest
from .config import load_qa_project
from .coverage_confidence import summarize_coverage
from .execution.ledger_journal import LEDGER_JOURNAL_NAME, merge_ledger_journals
from .plan import (
    PlanDiff,
    build_operation_coverage,
    build_plan,
    diff_plan_dicts,
    find_coverage_guidance,
    load_lock,
    lock_path,
    write_plan_json,
)
from .pytest_plugin import items
from .reporting import write_report
from .resource_integrity import IntegrityResult, write_integrity_files
from .results import TestResult, append_results_json, merge_worker_results_json
from .run_bundle import clear_run_incomplete, discard_run_dir_if_empty, mark_run_incomplete, write_run_manifest


def qa_run(
    project_dir: Path | str,
    environment: Optional[str] = None,
    results_out: Optional[Path | str] = None,
    plan_out: Optional[Path | str] = None,
    pytest_args: Optional[list[str]] = None,
    workers: Optional[int] = None,
    read_only: bool = False,
    profile: str = "observe",
    ledger_out: Optional[Path | str] = None,
) -> tuple[int, Path, Path]:
    """Returns (pytest_exit_code, plan_path, results_path).

    `workers`: run tests across N parallel processes (via pytest-xdist)
    instead of one at a time. Tests are independent of each other (each
    builds and cleans up its own fixtures), so this is safe -- opt in with
    `workers=N` (or `qa run --workers N`); omitted/1 keeps today's
    sequential behavior, which stays the default.

    `ledger_out`: where the append-only created-resource journal goes (the
    run folder's resource-ledger.jsonl for `qa_run_full`); omitted, no
    journal is kept."""
    project_dir = Path(project_dir)
    project = load_qa_project(project_dir)
    if environment is None:
        environment = next(iter(project.qa_config.environments.keys()))

    filtered = bool(pytest_args and any(arg == "-k" or arg.startswith("-k=") for arg in pytest_args))
    plan = build_plan(project, environment, enforce_coverage=not filtered, read_only=read_only, profile=profile)
    plan_path = Path(plan_out) if plan_out else project_dir / "plan.json"
    # The run folder is shared and archived: keep resolved case credentials
    # out of it. The runner restores them from the project's own secret store.
    write_plan_json(plan, plan_path, project.secret_values)

    results_path = Path(results_out) if results_out else project_dir / "results.json"

    items_file = str(Path(items.__file__))
    args = [
        items_file,
        "-q",
        f"--qa-project={project_dir}",
        f"--qa-environment={environment}",
        f"--qa-plan={plan_path}",
        f"--qa-results-out={results_path}",
    ]
    if ledger_out:
        args.append(f"--qa-ledger-out={ledger_out}")
    if workers and workers > 1:
        args.extend(["-n", str(workers)])
    if pytest_args:
        args.extend(pytest_args)

    try:
        # `plugin` is registered as an installed pytest11 entry point (see
        # pyproject.toml) rather than passed here via `plugins=[...]` -- an
        # xdist worker is a separate subprocess that only discovers plugins
        # that way, never through this in-process kwarg, so `--workers N`
        # requires it.
        exit_code = pytest.main(args)
        merge_worker_results_json(results_path, plan_path)
        return int(exit_code), plan_path, results_path
    finally:
        if ledger_out:
            merge_ledger_journals(Path(ledger_out))


def summarize_results(results_path: Path | str) -> dict[str, int]:
    from .reporting.results_stream import iter_results_rows

    return _count_statuses(iter_results_rows(results_path))


def _count_statuses(rows) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return counts


class NoResultsError(Exception):
    """The run ended without producing results.json (e.g. `-k` matched nothing)."""


@dataclass
class RunFolderResult:
    run_dir: Path
    plan_path: Path
    results_path: Path
    report_path: Path
    manifest_path: Path
    pytest_exit_code: int
    counts: dict[str, int]
    plan_diff: Optional[PlanDiff] = None  # None if the project has no plan.lock.json yet
    integrity: Optional[IntegrityResult] = None  # the resource-integrity gate verdict
    cleanup_manifest_path: Optional[Path] = None  # set only when something must still be removed
    release_decision_path: Optional[Path] = None

    @property
    def exit_code(self) -> int:
        return self.pytest_exit_code


def _integrity_result(integrity: IntegrityResult) -> TestResult:
    """One synthetic row so Excel, findings and `qa report` show a failed gate."""
    return TestResult(
        test_id="resource-integrity",
        operation_id="engine:resource-integrity",
        rule="EXT",
        status="Fail",
        expected_status=None,
        actual_status=None,
        elapsed_ms=None,
        request={},
        response=None,
        error="resource integrity gate failed: " + "; ".join(integrity.problems),
        metadata={
            "kind": "resource_integrity",
            "module": "Resource integrity",
            "case_name": "Every created resource is cleaned up",
            "source": "resource-ledger.jsonl",
        },
        cause="cleanup",
        evidence={"cleanup": {"passed": False, "errors": integrity.problems}, "request_sent": False},
    )


def run_folder_name(environment: str, when: datetime, username: Optional[str] = None) -> str:
    username = username or getpass.getuser()
    # Seconds, not just minutes -- avoids two runs in the same minute colliding.
    # Minute-only let two runs within the same minute collide on one folder
    # name; qa_run_full's own collision check below is the real guarantee
    # (two runs in the same SECOND still can't overwrite each other), this
    # just makes a collision rare in the first place.
    return f"{when:%Y-%m-%d_%H%M%S}_{username}_{environment}"


def create_run_dir(runs_dir: Path, base_name: str) -> Path:
    """Atomically claim a fresh ``runs/<base_name>[-N]`` folder.

    ``mkdir(exist_ok=False)`` is the claim: two processes starting in the same
    second cannot both win the same name; the loser takes the next suffix."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    suffix = 1
    while True:
        candidate = runs_dir / (base_name if suffix == 1 else f"{base_name}-{suffix}")
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            suffix += 1
        except OSError as exc:
            raise AtomicWriteError(describe_os_error(candidate, exc, "create run folder")) from exc


def qa_run_full(
    project_dir: Path | str,
    environment: Optional[str] = None,
    template_path: Optional[Path | str] = None,
    pytest_args: Optional[list[str]] = None,
    when: Optional[datetime] = None,
    workers: Optional[int] = None,
    read_only: bool = False,
    profile: str = "observe",
) -> RunFolderResult:
    """The full `qa run`: plan -> execute -> results.json -> Excel report,
    all written into a fresh runs/<date>_<time>_<username>_<environment>/
    folder."""
    # Resolve to an absolute path FIRST: a relative "." would otherwise give
    # an empty `.name` below, producing a nameless "_QA_Report.xlsx".
    project_dir = Path(project_dir).resolve()
    project = load_qa_project(project_dir)
    if environment is None:
        environment = next(iter(project.qa_config.environments.keys()))

    # Fail before executing anything: a corrupt lockfile would otherwise only
    # surface after the whole run, leaving a run folder without a manifest.
    load_lock(lock_path(project_dir))

    when = when or datetime.now()
    base_name = run_folder_name(environment, when)
    run_dir = project_dir / "runs" / base_name
    # A second run landing on the exact same name (two runs in the same
    # second, or an old run from a previous minute-only-named version of
    # this folder) must never silently overwrite the first one's report --
    # found via an adversarial pass where exist_ok=True let that happen with
    # zero warning. Each collision gets its own, still-deterministic-per-call
    # suffix rather than clobbering anything already on disk.
    run_dir = create_run_dir(project_dir / "runs", base_name)
    mark_run_incomplete(run_dir)

    plan_path = run_dir / "plan.json"
    results_path = run_dir / "results.json"

    try:
        exit_code, plan_path, results_path = qa_run(
            project_dir,
            environment=environment,
            results_out=results_path,
            plan_out=plan_path,
            pytest_args=pytest_args,
            workers=workers,
            read_only=read_only,
            profile=profile,
            ledger_out=run_dir / LEDGER_JOURNAL_NAME,
        )
    except BaseException:
        # Planning can be refused (coverage gap, missing test data) before
        # anything is written; don't leave an empty run folder behind.
        try:
            if not results_path.exists():
                plan_path.unlink(missing_ok=True)  # a lone plan.json is not evidence
            discard_run_dir_if_empty(run_dir)  # only when empty -- never removes evidence
        except OSError:
            pass
        raise

    cleanup_manifest_path: Optional[Path] = None
    if not results_path.is_file():
        # Whatever the run created before it died is still evidence, and may
        # still exist on the target: keep the ledger and say what to remove.
        if (run_dir / LEDGER_JOURNAL_NAME).is_file():
            write_integrity_files(run_dir)
            write_cleanup_manifest(run_dir, project, environment)
        # pytest exit 5 = nothing collected (a `-k` that matches no test).
        # No evidence exists, so don't leave a half-built run folder behind
        # for `qa report` / `verify-run` to trip over.
        for leftover in (plan_path, run_dir / "plan.json"):
            try:
                leftover.unlink()
            except OSError:
                pass
        discard_run_dir_if_empty(run_dir)
        selector = next((a for a in (pytest_args or []) if a == "-k"), None)
        if exit_code == 5 or selector:
            raise NoResultsError("No checks matched the -k filter, so nothing was run. Check the expression against `qa plan` test IDs.")
        raise NoResultsError(f"The run ended (pytest exit code {exit_code}) before any results were written, so no run bundle was created.")

    # Specialist engines run after the deterministic Govi Testing Engine suite and publish
    # standard JUnit. Their normalized results join the same evidence stream
    # before reporting, so one workbook and one exit code cover the product.
    if project.qa_config.integrations:
        from .integrations import run_integrations

        integration_run = run_integrations(project, environment, run_dir)
        append_results_json(integration_run.results, results_path)
        if integration_run.failed and exit_code == 0:
            exit_code = 1

    # Resource-integrity gate: judged from the append-only ledger only, and
    # written before the manifest so the files are hashed and verified.
    integrity = write_integrity_files(run_dir)
    cleanup_manifest_path = write_cleanup_manifest(run_dir, project, environment)
    if not integrity.passed:
        append_results_json([_integrity_result(integrity)], results_path)
        if exit_code == 0:
            exit_code = 1

    # Keep raw rows as the audit trail while also producing a deterministic,
    # human-scale finding view from the final merged evidence stream.
    from .findings import consolidate_findings, export_findings_json, export_findings_markdown

    # One strict read serves the status counts and the findings; the rows are
    # released before the workbook is built (it re-streams the file itself).
    from .reporting.results_stream import iter_results_rows, sanitize_result_rows

    result_rows = list(iter_results_rows(results_path))
    counts = _count_statuses(result_rows)
    findings = consolidate_findings({"results": result_rows})
    # The workbook consolidates the repaired rows when a row had defects;
    # only hand it ours when the rows were clean, so both views stay identical.
    rows_were_clean = sanitize_result_rows(result_rows)[0] is result_rows
    del result_rows
    findings_json_path = export_findings_json(findings, run_dir / "findings.json")
    findings_markdown_path = export_findings_markdown(
        findings, run_dir / "findings.md", title=f"{project_dir.name} findings",
    )

    filtered_run = any(a == "-k" or a.startswith("-k=") for a in (pytest_args or []))

    # One conservative answer shared by the evaluator, QA-team and CI pilot
    # paths. The detailed results and findings remain the audit trail.
    from .release_decision import decide_release, write_release_decision

    decision = decide_release(
        iter_results_rows(results_path),
        integrity_passed=integrity.passed,
        partial_run=filtered_run,
    )
    release_decision_path, release_decision_markdown_path = write_release_decision(decision, run_dir)

    report_path = run_dir / f"{project_dir.name}_QA_Report.xlsx"
    notes = []
    if filtered_run:
        notes.append(f"filtered with pytest {' '.join(pytest_args)} - only the selected checks ran")
    if profile != "observe":
        notes.append(f"{profile} profile - checks whose expectation is inferred or unresolved were blocked")
    partial_note = "; ".join(notes) or None
    template = Path(template_path) if template_path else project_dir / "templates" / "tracker.xlsx"
    # Same enforce_coverage=False rebuild the Excel coverage-guidance column
    # already needed (no fresh checks were run between plan and report, so
    # replanning is deterministic): reused here to also turn this run's own
    # execution evidence into a coverage-confidence verdict per operation,
    # the same artifact `qa coverage-confidence` produces standalone.
    plan_for_coverage = build_plan(project, environment, enforce_coverage=False, read_only=read_only, profile=profile)
    operation_coverage_rows = build_operation_coverage(
        plan_for_coverage, project.contract, project.qa_config.coverage_exceptions,
        results=iter_results_rows(results_path),
    )
    coverage_confidence_path = run_dir / "coverage-confidence.json"
    write_json_atomic(coverage_confidence_path, summarize_coverage(operation_coverage_rows).to_dict())
    write_report(
        results_path,
        report_path,
        summary_threshold=project.qa_config.summary_threshold,
        template_path=template if template.is_file() else None,
        failure_categories=project.qa_config.failure_categories.model_dump(),
        partial_note=partial_note,
        findings=findings if rows_were_clean else None,
        commitments=[c.model_dump() for c in project.commitments.commitments],
        coverage_guidance=[item.to_json_dict() for item in find_coverage_guidance(project, plan_for_coverage)],
    )

    try:
        engine_version = version("vqa-engine")
    except PackageNotFoundError:
        engine_version = "unknown"
    spec_path = project_dir / project.qa_config.spec if project.qa_config.spec else None
    target_url = project.qa_config.environments[environment].url
    manifest_path = write_run_manifest(
        run_dir,
        environment=environment,
        counts=counts,
        artifacts={
            "plan": plan_path,
            "results": results_path,
            "report": report_path,
            "findings_json": findings_json_path,
            "findings_markdown": findings_markdown_path,
            "release_decision": release_decision_path,
            "release_decision_markdown": release_decision_markdown_path,
            "coverage_confidence": coverage_confidence_path,
        },
        spec_sha256=hashlib.sha256(spec_path.read_bytes()).hexdigest() if spec_path else None,
        target_fingerprint=hashlib.sha256(target_url.encode("utf-8")).hexdigest() if target_url else None,
        vqa_version=engine_version,
        partial_note=partial_note,
        profile=profile,
    )

    clear_run_incomplete(run_dir)  # the bundle is now complete and verifiable

    locked = load_lock(lock_path(project_dir))
    plan_diff = None
    if locked is not None:
        current_by_id = {t["test_id"]: t for t in json.loads(plan_path.read_text(encoding="utf-8"))["tests"]}
        plan_diff = diff_plan_dicts(current_by_id, locked, project.secret_values)

    return RunFolderResult(
        run_dir=run_dir,
        plan_path=plan_path,
        results_path=results_path,
        report_path=report_path,
        manifest_path=manifest_path,
        pytest_exit_code=exit_code,
        counts=counts,
        plan_diff=plan_diff,
        integrity=integrity,
        cleanup_manifest_path=cleanup_manifest_path,
        release_decision_path=release_decision_path,
    )
