"""Turns plan.json entries into pytest test items.

Design note: rather than hand-rolling pytest.Item/Collector subclasses, this
uses the officially-supported `pytest_generate_tests` parametrization hook to
create one test invocation per plan entry, node-ID'd by the plan's own
stable test_id (e.g. `test_plan_entry[createWidget.happy]`). That keeps
`pytest -k happy` working exactly as the build doc's M4 acceptance test
expects, while staying inside pytest's public collection API.

A BLOCKED baseline surfaces as `pytest.skip(reason)` -- a distinctly-labeled
skip, never a pass or a fail. Actual execution/cleanup/redaction is done by
execution/runner.py; this module only translates its outcome into
pass/skip/fail and accumulates results for the session-end results.json write.

Parallel runs (`qa run --workers N`, via pytest-xdist): each worker process
gets its own `qa_session_context` (its own Transport/Playwright instance --
tests are independent of each other, so this is safe), and so would each
write its own partial results.json if they all wrote to the same path.
Instead each worker writes to a worker-ID'd sibling file; orchestrate.py
merges them back into one results.json, in plan order, once every worker
has finished. Not under xdist (the default), `config.workerinput` doesn't
exist and this collapses to writing results_path directly, same as before.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ..baseline.qa_data import load_qa_data
from ..config import load_local_secrets, load_qa_project
from ..execution.bindings import generate_run_id
from ..execution.transport import Transport
from ..execution.runner import run_test
from ..execution.ui import UIRuntime
from ..results import write_results_json


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("vqa-engine")
    group.addoption("--qa-project", action="store", default=None, help="QA project directory")
    group.addoption("--qa-environment", action="store", default=None, help="Environment name from qa.yaml")
    group.addoption("--qa-plan", action="store", default=None, help="Path to plan.json (default: <project>/plan.json)")
    group.addoption("--qa-results-out", action="store", default=None, help="Where to write results.json")
    group.addoption(
        "--qa-ui-session-cache",
        action="store",
        default=None,
        help="Shared directory coordinating ui.login across --workers processes (set by orchestrate.py)",
    )


def _plan_path(config: pytest.Config) -> Path | None:
    project_dir = config.getoption("--qa-project")
    if not project_dir:
        return None
    explicit = config.getoption("--qa-plan")
    return Path(explicit) if explicit else Path(project_dir) / "plan.json"


def _load_plan_tests(config: pytest.Config) -> list[dict]:
    path = _plan_path(config)
    if path is None or not path.is_file():
        return []
    return json.loads(path.read_text(encoding="utf-8"))["tests"]


def _results_write_path(config: pytest.Config, base_path: Path) -> Path:
    """The path THIS process should write to: an xdist worker writes to its
    own sibling file (see module docstring); the controller process (or a
    plain non-parallel run) writes results_path directly."""
    workerinput = getattr(config, "workerinput", None)
    if not workerinput:
        return base_path
    worker_id = workerinput["workerid"]
    return base_path.with_name(f"{base_path.stem}.worker-{worker_id}{base_path.suffix}")


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "plan_test_id" not in metafunc.fixturenames:
        return
    tests = _load_plan_tests(metafunc.config)
    ids = [t["test_id"] for t in tests]
    metafunc.parametrize("plan_test_id", ids, ids=ids)


@pytest.fixture(scope="session")
def qa_session_context(request: pytest.FixtureRequest):
    project_dir = request.config.getoption("--qa-project")
    if not project_dir:
        pytest.skip("--qa-project not supplied")

    project = load_qa_project(project_dir)
    environment = request.config.getoption("--qa-environment") or next(
        iter(project.qa_config.environments.keys())
    )
    env_config = project.qa_config.environments[environment]
    qa_data = load_qa_data(project.project_dir, environment)
    plan_tests = _load_plan_tests(request.config)
    run_id = generate_run_id(environment, datetime.now(timezone.utc))

    results_out = request.config.getoption("--qa-results-out")
    results_path = Path(results_out) if results_out else Path(project_dir) / "results.json"
    results_write_path = _results_write_path(request.config, results_path)

    session_cache_option = request.config.getoption("--qa-ui-session-cache")

    with Transport(env_config.url) as transport:
        # Only built if this environment has a ui_url; the browser itself
        # launches lazily on the first UI test, so API-only runs never start one.
        ui_runtime = (
            UIRuntime(
                transport,
                env_config.ui_url,
                project.qa_config.ui,
                load_local_secrets(project.project_dir),
                screenshot_dir=results_path.parent / "screenshots",
                session_cache_dir=Path(session_cache_option) if session_cache_option else None,
                video_dir=results_path.parent / "videos",
                trace_dir=results_path.parent / "traces",
            )
            if env_config.ui_url
            else None
        )
        ctx = SimpleNamespace(
            project=project,
            environment=environment,
            env_config=env_config,
            qa_data=qa_data,
            plan_tests={t["test_id"]: t for t in plan_tests},
            plan_order=[t["test_id"] for t in plan_tests],
            transport=transport,
            run_id=run_id,
            results={},
            ui_runtime=ui_runtime,
        )
        try:
            yield ctx
        finally:
            if ui_runtime is not None:
                ui_runtime.close()

    ordered_results = [ctx.results[tid] for tid in ctx.plan_order if tid in ctx.results]
    write_results_json(ordered_results, results_write_path)


def run_one(plan_test_id: str, ctx) -> None:
    """Shared by items.py's test function: run one plan entry, record its
    result, and translate the outcome into pass/skip/fail. Kept here (in the
    hook-providing plugin module) rather than in items.py so items.py can
    stay a plain, pytest-collectable test file with no hook implementations
    of its own -- see items.py's module docstring for why that split exists.
    """
    test_def = ctx.plan_tests[plan_test_id]

    result = run_test(
        test_def,
        ctx.project.contract,
        ctx.project.resources,
        ctx.qa_data,
        ctx.transport,
        ctx.run_id,
        ctx.project.qa_config.sensitive_fields,
        extra_headers=ctx.env_config.headers,
        latency_thresholds_ms=ctx.project.qa_config.latency_thresholds_ms,
        error_envelope_schema=ctx.project.qa_config.error_envelope_schema,
        secondary_tenant_headers=ctx.env_config.secondary_tenant_headers,
        ui_runtime=ctx.ui_runtime,
    )
    ctx.results[plan_test_id] = result

    if result.status == "Blocked":
        pytest.skip(f"BLOCKED: {result.error}")

    assert result.status == "Pass", result.error
