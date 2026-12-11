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
from ..execution.ledger_journal import LedgerJournal, configure_ledger_journal, set_journal_test
from ..execution.transport import Transport
from ..execution.runner import run_test
from ..execution.redact import redact_request
from ..plan.lockfile import mask_secrets, unmask_secrets
from ..results import TestResult, write_results_json
from ..results.model import RowSpill, masked_row, result_row_text, secrets_rename_results_key, write_row_texts


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("vqa-engine")
    group.addoption("--qa-project", action="store", default=None, help="QA project directory")
    group.addoption("--qa-environment", action="store", default=None, help="Environment name from qa.yaml")
    group.addoption("--qa-plan", action="store", default=None, help="Path to plan.json (default: <project>/plan.json)")
    group.addoption("--qa-results-out", action="store", default=None, help="Where to write results.json")
    group.addoption(
        "--qa-ledger-out",
        action="store",
        default=None,
        help="Append-only journal of every created/cleaned resource (set by orchestrate.py)",
    )


class _SessionContext(SimpleNamespace):
    """Holds unmasked plan requests and the project; pytest prints fixture and
    argument reprs in failure tracebacks, which must not expose them."""

    def __repr__(self) -> str:
        return "<qa session context: contents hidden>"


def _secret_values(ctx) -> dict[str, str]:
    return getattr(ctx.project, "secret_values", None) or {}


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


def _ledger_write_path(config: pytest.Config, base_path: Path) -> Path:
    """Like results: an xdist worker journals to its own sibling, merged later."""
    workerinput = getattr(config, "workerinput", None)
    if not workerinput:
        return base_path
    return base_path.with_name(f"{base_path.stem}.worker-{workerinput['workerid']}{base_path.suffix}")


def _id_sensitive_resources(project) -> set[str]:
    """Resources whose id field is named in sensitive_fields (their ids are masked)."""
    sensitive = {f.lower() for f in project.qa_config.sensitive_fields}
    names = set()
    for name, definition in project.resources.resources.items():
        leaf = definition.id.rstrip("]").replace("[", ".").split(".")[-1].lower()
        if leaf in sensitive:
            names.add(name)
    return names


def _journal_path(results_write_path: Path) -> Path:
    return results_write_path.with_name(f"{results_write_path.stem}.journal{results_write_path.suffix}l")


def _journal(ctx, result: TestResult) -> None:
    """Appends one finished result to this process's crash journal.

    results.json is only written when the session ends cleanly; a worker
    that is killed mid-run (OOM, a browser crash, a hard timeout) would
    otherwise take every result it had already produced down with it. The
    journal survives such a death and merge_worker_results_json folds it in.
    Best-effort: a journal write failure must never fail the test itself."""
    path = getattr(ctx, "journal_path", None)
    if path is None:
        return
    try:
        payload = mask_secrets(result.to_json_dict(), ctx.project.secret_values)
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, sort_keys=True, ensure_ascii=True, default=str) + "\n")
    except Exception:
        pass


_SPILLED = object()  # ctx.results placeholder: the rendered row lives in ctx.result_spill


def _retain(ctx, test_id: str) -> None:
    """Park the finished result's rendered results.json row in a temp file and
    drop the TestResult (request/response bodies dominate memory on big runs).
    Rendering now is byte-for-byte what the end-of-session write would do;
    any failure keeps the object in memory so the old path still handles it."""
    spill = getattr(ctx, "result_spill", None)
    result = ctx.results.get(test_id)
    if spill is None or result is None or result is _SPILLED:
        return
    try:
        spill.put(test_id, result_row_text(masked_row(result.to_json_dict(), ctx.project.secret_values)))
    except Exception:
        spill.discard(test_id)  # an earlier run of this id must not shadow the in-memory one
        return
    ctx.results[test_id] = _SPILLED


def _ordered_row_texts(ctx):
    for tid in ctx.plan_order:
        if tid not in ctx.results:
            continue
        held = ctx.results[tid]
        if held is _SPILLED:
            yield ctx.result_spill.get(tid)
        else:
            yield result_row_text(masked_row(held.to_json_dict(), ctx.project.secret_values))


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
    plan_tests = unmask_secrets(_load_plan_tests(request.config), project.secret_values)
    run_id = generate_run_id(environment, datetime.now(timezone.utc))

    results_out = request.config.getoption("--qa-results-out")
    results_path = Path(results_out) if results_out else Path(project_dir) / "results.json"
    results_write_path = _results_write_path(request.config, results_path)

    ledger_option = request.config.getoption("--qa-ledger-out")
    if ledger_option:
        configure_ledger_journal(LedgerJournal(
            _ledger_write_path(request.config, Path(ledger_option)),
            secrets=project.secret_values.values(),
            id_redacted_resources=_id_sensitive_resources(project),
        ))

    with Transport(env_config.url) as transport:
        ctx = _SessionContext(
            project=project,
            environment=environment,
            env_config=env_config,
            qa_data=qa_data,
            plan_tests={t["test_id"]: t for t in plan_tests},
            plan_order=[t["test_id"] for t in plan_tests],
            transport=transport,
            run_id=run_id,
            results={},
            journal_path=_journal_path(results_write_path),
            # Whole-document masking (a secret inside the key "results") cannot be done per row.
            result_spill=None if secrets_rename_results_key(project.secret_values) else RowSpill(),
        )
        try:
            yield ctx
        finally:
            configure_ledger_journal(None)

    try:
        if ctx.result_spill is None:
            ordered_results = [ctx.results[tid] for tid in ctx.plan_order if tid in ctx.results]
            write_results_json(ordered_results, results_write_path, project.secret_values)
        else:
            write_row_texts(results_write_path, _ordered_row_texts(ctx))
    finally:
        if ctx.result_spill is not None:
            ctx.result_spill.close()
    # The complete file supersedes the journal.
    try:
        ctx.journal_path.unlink()
    except OSError:
        pass


def run_one(plan_test_id: str, ctx) -> None:
    """Shared by items.py's test function: run one plan entry, record its
    result, and translate the outcome into pass/skip/fail. Kept here (in the
    hook-providing plugin module) rather than in items.py so items.py can
    stay a plain, pytest-collectable test file with no hook implementations
    of its own -- see items.py's module docstring for why that split exists.
    """
    test_def = ctx.plan_tests[plan_test_id]
    set_journal_test(plan_test_id)

    try:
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
        )
    except Exception as exc:
        # A crash inside the engine must never silently drop the test: without
        # a recorded result the report looks cleaner than the run really was.
        ctx.results[plan_test_id] = TestResult(
            test_id=plan_test_id,
            operation_id=test_def["operation_id"],
            rule=test_def["rule"],
            status="EngineError",
            expected_status=test_def.get("expected_status"),
            actual_status=None,
            elapsed_ms=None,
            request=redact_request(test_def.get("request") or {}, ctx.project.qa_config.sensitive_fields),
            response=None,
            error=mask_secrets(f"engine crashed running this test: {type(exc).__name__}: {exc}", _secret_values(ctx)),
            metadata=dict(test_def.get("metadata") or {}),
            cause="engine",
        )
        _journal(ctx, ctx.results[plan_test_id])
        # pytest prints the exception text and traceback into the console and
        # junit XML; the original message may quote a resolved credential.
        safe = ctx.results[plan_test_id].error
        _retain(ctx, plan_test_id)
        try:
            replacement: BaseException = type(exc)(safe)
        except Exception:  # an exception type with a custom constructor
            replacement = RuntimeError(safe)
        raise replacement from None
    ctx.results[plan_test_id] = result
    _journal(ctx, result)
    _retain(ctx, plan_test_id)

    if result.status == "Blocked":
        pytest.skip(mask_secrets(f"BLOCKED: {result.error}", _secret_values(ctx)))

    # The console and --junit-xml carry this text; results.json is masked on
    # write, so mask here too.
    assert result.status == "Pass", mask_secrets(result.error, _secret_values(ctx))
