"""Orchestrates `qa run`: plan -> execute (via pytest) -> results.json ->
Excel report, written into a fresh timestamped run folder.

`qa_run` is the M4-era building block: plan + execute + results.json only,
still used directly by tests that don't need a full run folder. `qa_run_full`
is the M7 daily-driver: it also renders the Excel tracker and lays out
runs/<date>_<time>_<username>_<environment>/ per the build doc's §7 layout.
"""

from __future__ import annotations

import getpass
import json
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import pytest

from .config import load_qa_project
from .plan import PlanDiff, build_plan, diff_plan_dicts, load_lock, lock_path, write_plan_json
from .pytest_plugin import items
from .reporting import write_report
from .results import merge_worker_results_json


def qa_run(
    project_dir: Path | str,
    environment: Optional[str] = None,
    results_out: Optional[Path | str] = None,
    plan_out: Optional[Path | str] = None,
    pytest_args: Optional[list[str]] = None,
    workers: Optional[int] = None,
) -> tuple[int, Path, Path]:
    """Returns (pytest_exit_code, plan_path, results_path).

    `workers`: run tests across N parallel processes (via pytest-xdist)
    instead of one at a time. Tests are independent of each other (each
    builds and cleans up its own fixtures), so this is safe -- opt in with
    `workers=N` (or `qa run --workers N`); omitted/1 keeps today's
    sequential behavior, which stays the default."""
    project_dir = Path(project_dir)
    project = load_qa_project(project_dir)
    if environment is None:
        environment = next(iter(project.qa_config.environments.keys()))

    plan = build_plan(project, environment)
    plan_path = Path(plan_out) if plan_out else project_dir / "plan.json"
    write_plan_json(plan, plan_path)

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
    # With more than one worker, each gets its own UIRuntime in its own
    # process; without coordination each would run ui.login independently,
    # and a real app that only allows one active session per account could
    # have those concurrent logins invalidate each other mid-run. A shared
    # directory, fresh for this run and deleted when it ends, lets every
    # worker's UIRuntime agree on exactly one real login (see
    # UIRuntime._ensure_logged_in_via_shared_cache). Not needed (and not
    # created) for a single-worker run -- that process already only logs in
    # once, same as always.
    session_cache_dir: Optional[Path] = None
    if workers and workers > 1:
        args.extend(["-n", str(workers)])
        session_cache_dir = Path(tempfile.mkdtemp(prefix="vqa-ui-session-cache-"))
        args.append(f"--qa-ui-session-cache={session_cache_dir}")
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
        if session_cache_dir is not None:
            shutil.rmtree(session_cache_dir, ignore_errors=True)


def summarize_results(results_path: Path | str) -> dict[str, int]:
    data = json.loads(Path(results_path).read_text(encoding="utf-8"))
    counts: dict[str, int] = {}
    for r in data["results"]:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return counts


@dataclass
class RunFolderResult:
    run_dir: Path
    plan_path: Path
    results_path: Path
    report_path: Path
    pytest_exit_code: int
    counts: dict[str, int]
    plan_diff: Optional[PlanDiff] = None  # None if the project has no plan.lock.json yet


def run_folder_name(environment: str, when: datetime, username: Optional[str] = None) -> str:
    username = username or getpass.getuser()
    # Seconds, not just minutes -- matches cli.py's own har_import_folder_name.
    # Minute-only let two runs within the same minute collide on one folder
    # name; qa_run_full's own collision check below is the real guarantee
    # (two runs in the same SECOND still can't overwrite each other), this
    # just makes a collision rare in the first place.
    return f"{when:%Y-%m-%d_%H%M%S}_{username}_{environment}"


def qa_run_full(
    project_dir: Path | str,
    environment: Optional[str] = None,
    template_path: Optional[Path | str] = None,
    pytest_args: Optional[list[str]] = None,
    when: Optional[datetime] = None,
    workers: Optional[int] = None,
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

    when = when or datetime.now()
    base_name = run_folder_name(environment, when)
    run_dir = project_dir / "runs" / base_name
    # A second run landing on the exact same name (two runs in the same
    # second, or an old run from a previous minute-only-named version of
    # this folder) must never silently overwrite the first one's report --
    # found via an adversarial pass where exist_ok=True let that happen with
    # zero warning. Each collision gets its own, still-deterministic-per-call
    # suffix rather than clobbering anything already on disk.
    suffix = 2
    while run_dir.exists():
        run_dir = project_dir / "runs" / f"{base_name}-{suffix}"
        suffix += 1
    run_dir.mkdir(parents=True)

    plan_path = run_dir / "plan.json"
    results_path = run_dir / "results.json"

    exit_code, plan_path, results_path = qa_run(
        project_dir,
        environment=environment,
        results_out=results_path,
        plan_out=plan_path,
        pytest_args=pytest_args,
        workers=workers,
    )

    report_path = run_dir / f"{project_dir.name}_QA_Report.xlsx"
    template = Path(template_path) if template_path else project_dir / "templates" / "tracker.xlsx"
    write_report(
        results_path,
        report_path,
        summary_threshold=project.qa_config.summary_threshold,
        template_path=template if template.is_file() else None,
        failure_categories=project.qa_config.failure_categories.model_dump(),
        commitments=[c.model_dump() for c in project.commitments.commitments],
    )

    counts = summarize_results(results_path)

    locked = load_lock(lock_path(project_dir))
    plan_diff = None
    if locked is not None:
        current_by_id = {t["test_id"]: t for t in json.loads(plan_path.read_text(encoding="utf-8"))["tests"]}
        plan_diff = diff_plan_dicts(current_by_id, locked)

    return RunFolderResult(
        run_dir=run_dir,
        plan_path=plan_path,
        results_path=results_path,
        report_path=report_path,
        pytest_exit_code=exit_code,
        counts=counts,
        plan_diff=plan_diff,
    )
