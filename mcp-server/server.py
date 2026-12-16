"""MCP server wrapping the `qa` CLI (Govi Testing Engine) as a set of safe,
curated tools -- not a 1:1 mirror of every CLI flag.

Design rules (see mcp-server/README.md for the rationale):

- Every call to `qa` goes through _run_qa(): list args, never shell=True,
  always a timeout, always an absolute, existence-checked project_dir.
- Nothing here guesses at a project the user hasn't pointed it at, and
  nothing here invents a value the underlying engine itself would refuse
  to invent -- this layer is a safety-preserving transport, not a second
  opinion on top of the engine's own rules.
- Exactly one tool (`qa_run_with_writes`) can send a mutating request to a
  real target. It is gated by MCP elicitation: the server itself prompts
  the connected human, through the client's own UI, before the command is
  even built -- not by the calling model supplying a password-like string
  it could type on its own. That is on top of, not instead of, the
  engine's own `--approve-writes` flag and its three built-in safety
  gates. Every other tool either sends no request at all, or sends
  read-only requests only.
- Tool outputs are typed Pydantic models (MCP "structured content"), not
  untyped JSON-as-text, so a client gets a real schema to validate
  against. They favor the engine's own structured artifacts (release
  decision, findings, coverage confidence) over raw stdout, because
  that's what lets an assistant reason about the result instead of just
  echoing it back.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

mcp = MCPServer(
    name="vqa-engine",
    title="Govi Testing Engine",
    description=(
        "Deterministic REST/OpenAPI contract-testing engine. Generates and "
        "runs API tests from an OpenAPI/Swagger spec -- no AI, no randomness "
        "at run time -- with safety gates (read-only by default, writes "
        "require explicit, elicited human approval) before anything "
        "touches a real target."
    ),
    version="0.2.0",
)

_DEFAULT_TIMEOUT_S = 300


class QAError(ToolError):
    """A clear, already-explained failure -- surfaced to the model as
    `is_error=True` with this message, never a generic crash string."""


# --------------------------------------------------------------------------
# Structured result models. Every tool returns one of these (MCP structured
# content) instead of a bare dict, so a client has a real schema to read.
# The nested engine artifacts (plan, findings, coverage, ...) are kept as
# dict[str, Any] rather than hand-modeled field-by-field: their shape is the
# engine's own and can grow, and re-deriving a full schema for each would
# drift out of sync with the engine faster than this server gets updated.
# --------------------------------------------------------------------------
class QACommandResult(BaseModel):
    command: str = Field(description="The exact `qa ...` command line that was run.")
    exit_code: int = Field(description="0 means every executed check passed; nonzero means a failure, a block, or an engine error.")
    stdout: str
    stderr: str


class RunArtifacts(BaseModel):
    run_dir: str | None = Field(default=None, description="The run folder these artifacts came from, or None if no run folder was found.")
    note: str | None = None
    release_decision: dict[str, Any] | None = Field(default=None, description="The engine's own headline verdict for this run (release-decision.json).")
    findings: dict[str, Any] | None = Field(default=None, description="Defects found, with confidence and evidence (findings.json), capped at 20 per call.")
    run_manifest: dict[str, Any] | None = Field(default=None, description="The run's manifest (run-manifest.json): environment, timing, test counts.")


class QATryResult(QACommandResult):
    artifacts: RunArtifacts | None = None


class QANewProjectResult(QACommandResult):
    pass


class QACheckResult(QACommandResult):
    plan: dict[str, Any] | None = Field(default=None, description="The compiled test plan (plan.json): every test Govi Testing Engine would run, and why each Blocked one is blocked.")


class QACoverageResult(QACommandResult):
    coverage_confidence: dict[str, Any] | None = Field(default=None, description="Per-operation coverage classification (coverage-confidence.json), capped at 50 operations per call.")


class QARunResult(QACommandResult):
    artifacts: RunArtifacts


class QAPreviewRunResult(QACommandResult):
    preview: dict[str, Any] | None = Field(default=None, description="Planned reads/writes/resources/cleanup/rate risks (preview-run.json) -- what a run WOULD do. Sends no requests.")


class QAVerifyRunResult(QACommandResult):
    verified: bool = Field(description="True iff the run bundle's evidence hashes matched (exit_code == 0) -- the report has not been altered since it was written.")


class QACompareResult(QACommandResult):
    pass


class QASuggestFixturesResult(QACommandResult):
    proposed_fixtures_path: str | None = None
    proposed_fixtures_yaml: str | None = Field(default=None, description="The content of the written review draft, for a human to read before accepting any of it.")


class WriteApproval(BaseModel):
    """The schema MCP elicitation presents to the human -- not the model --
    before `qa_run_with_writes` is allowed to build its command line."""

    approve_writes_against_live_target: bool = Field(
        description=(
            "Set to true ONLY if you want this run to send real POST/PUT/"
            "PATCH/DELETE requests against the live target configured in "
            "this project's qa.yaml. False (or declining/cancelling this "
            "prompt) refuses the run; nothing is sent."
        )
    )


# --------------------------------------------------------------------------
# Subprocess + artifact helpers
# --------------------------------------------------------------------------
def _qa_executable() -> str:
    exe = shutil.which("qa")
    if exe is None:
        raise QAError(
            "the `qa` CLI isn't on PATH. Install the engine this server "
            "wraps first: pip install -e . (from the vqa-engine repo), or "
            "pip install vqa-engine if it's published."
        )
    return exe


def _resolve_existing_dir(path: str, *, label: str = "project_dir") -> Path:
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_dir():
        raise QAError(f"{label} does not exist or is not a directory: {resolved}")
    return resolved


def _run_qa(args: list[str], *, cwd: Path | None = None, timeout: int = _DEFAULT_TIMEOUT_S) -> QACommandResult:
    exe = _qa_executable()
    try:
        completed = subprocess.run(
            [exe, *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise QAError(f"`qa {' '.join(args)}` timed out after {timeout}s") from exc
    except OSError as exc:
        raise QAError(f"could not start `qa {' '.join(args)}`: {exc}") from exc
    return QACommandResult(
        command=f"qa {' '.join(args)}",
        exit_code=completed.returncode,
        stdout=completed.stdout.strip(),
        stderr=completed.stderr.strip(),
    )


def _load_json(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _latest_run_dir(project_dir: Path) -> Path | None:
    runs_dir = project_dir / "runs"
    if not runs_dir.is_dir():
        return None
    candidates = [p for p in runs_dir.iterdir() if p.is_dir()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _run_artifacts(project_dir: Path, run_dir: Path | None = None) -> RunArtifacts:
    """The small, structured subset of a run's output an assistant actually
    needs to reason about the result: the headline decision, the findings
    (defects, with confidence and evidence), and the manifest. Deliberately
    leaves out results.json (the full per-check log) and the Excel report --
    those are for a human opening the file, not for this tool's response.
    """
    target = run_dir or _latest_run_dir(project_dir)
    if target is None:
        return RunArtifacts(run_dir=None, note="no run folder found under project_dir/runs/")
    findings = _load_json(target / "findings.json")
    if isinstance(findings, dict) and isinstance(findings.get("findings"), list):
        findings = {**findings, "findings": findings["findings"][:20]}
    return RunArtifacts(
        run_dir=str(target),
        release_decision=_load_json(target / "release-decision.json"),
        findings=findings,
        run_manifest=_load_json(target / "run-manifest.json"),
    )


# --------------------------------------------------------------------------
# 1. qa_try -- zero-setup, read-only first look at an API from its spec.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Read-only first look at an API from its OpenAPI/Swagger spec (file "
        "path or https:// link). No project setup needed. Creates a "
        "throwaway project under --dir (default vqa-try) and runs the "
        "safe, read-only checks. Never sends a mutating request."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True),
)
def qa_try(spec: str, url: str | None = None, dir: str | None = None) -> QATryResult:
    args = ["try", spec, "--yes"]
    if url:
        args += ["--url", url]
    if dir:
        args += ["--dir", dir]
    result = _run_qa(args)
    project_dir = Path(dir).expanduser().resolve() if dir else Path.cwd() / "vqa-try"
    artifacts = _run_artifacts(project_dir) if project_dir.is_dir() else None
    return QATryResult(**result.model_dump(), artifacts=artifacts)


# --------------------------------------------------------------------------
# 2. qa_new_project -- scaffold a reviewable project from a spec.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Create a ready-to-edit QA project from an OpenAPI/Swagger spec "
        "(file path or https:// link). Writes qa.yaml, the spec copy, and a "
        "starter resources.yaml under project_dir -- sends no requests. Use "
        "this once per API you want to keep testing; qa_try is for a "
        "one-off look."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
)
def qa_new_project(
    spec: str,
    project_dir: str,
    url: str | None = None,
    environment: str | None = None,
    force: bool = False,
) -> QANewProjectResult:
    args = ["new", spec, "--dir", project_dir]
    if url:
        args += ["--url", url]
    if environment:
        args += ["--environment", environment]
    if force:
        args.append("--force")
    return QANewProjectResult(**_run_qa(args).model_dump())


# --------------------------------------------------------------------------
# 3. qa_check -- safe preflight. Never sends a request.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Safe preflight on an existing QA project: checks dependencies "
        "(doctor), validates config + spec (lint), and compiles the test "
        "plan. Never sends a single request to the target. Always safe to "
        "call before qa_run_readonly/qa_run_with_writes to see what would "
        "run and what's Blocked, and why."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
)
def qa_check(
    project_dir: str,
    environment: str | None = None,
    profile: str | None = None,
) -> QACheckResult:
    resolved = _resolve_existing_dir(project_dir)
    args = ["check", str(resolved)]
    if environment:
        args += ["--environment", environment]
    if profile:
        args += ["--profile", profile]
    result = _run_qa(args)
    return QACheckResult(**result.model_dump(), plan=_load_json(resolved / "plan.json"))


# --------------------------------------------------------------------------
# 4. qa_coverage_confidence -- what's actually tested vs blocked/unknown.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Classify every operation in the spec as covered, safely testable, "
        "blocked, unknown, or excluded-with-reason -- a structured answer "
        "to 'what's actually tested here, and what's missing and why'. "
        "Never sends a request."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
)
def qa_coverage_confidence(project_dir: str, environment: str | None = None) -> QACoverageResult:
    resolved = _resolve_existing_dir(project_dir)
    args = ["coverage-confidence", str(resolved)]
    if environment:
        args += ["--environment", environment]
    result = _run_qa(args)
    coverage = _load_json(resolved / "coverage-confidence.json")
    if isinstance(coverage, dict) and isinstance(coverage.get("operations"), list):
        ops = coverage["operations"]
        coverage = {**coverage, "operations": ops[:50], "operations_truncated": len(ops) > 50, "operations_total": len(ops)}
    return QACoverageResult(**result.model_dump(), coverage_confidence=coverage)


# --------------------------------------------------------------------------
# 5. qa_run_readonly -- executes real GET/HEAD checks only.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Run the test plan for real, but with every POST/PUT/PATCH/DELETE "
        "blocked regardless of project config (--read-only). Safe default "
        "for 'run my tests against the real API'. Returns the release "
        "decision and the findings (defects found, with confidence and "
        "evidence) -- not the full per-check log; use qa_report for that."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=False),
)
def qa_run_readonly(
    project_dir: str,
    environment: str | None = None,
    k: str | None = None,
    workers: int | None = None,
    profile: str | None = None,
    timeout_seconds: int = _DEFAULT_TIMEOUT_S,
) -> QARunResult:
    resolved = _resolve_existing_dir(project_dir)
    args = ["run", str(resolved), "--read-only"]
    if environment:
        args += ["--environment", environment]
    if k:
        args += ["-k", k]
    if workers:
        args += ["--workers", str(workers)]
    if profile:
        args += ["--profile", profile]
    result = _run_qa(args, timeout=timeout_seconds)
    return QARunResult(**result.model_dump(), artifacts=_run_artifacts(resolved))


# --------------------------------------------------------------------------
# 6. qa_preview_run -- what WOULD happen. Sends no requests.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Show the planned reads, writes, resources touched, cleanup, and "
        "rate-limit risks for a run -- without sending a single request. "
        "The natural last look before deciding whether qa_run_with_writes "
        "is actually warranted."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
)
def qa_preview_run(project_dir: str, environment: str | None = None) -> QAPreviewRunResult:
    resolved = _resolve_existing_dir(project_dir)
    args = ["preview-run", str(resolved)]
    if environment:
        args += ["--environment", environment]
    result = _run_qa(args)
    return QAPreviewRunResult(**result.model_dump(), preview=_load_json(resolved / "preview-run.json"))


# --------------------------------------------------------------------------
# 7. qa_run_with_writes -- the ONE tool that can mutate a real target.
#    Gated by MCP elicitation: the server asks the HUMAN, through the
#    client's own UI, not the calling model.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Run the FULL test plan, including POST/PUT/PATCH/DELETE requests "
        "against the real target. This is the only tool in this server "
        "that can change data on a live system. Before building any "
        "command, it elicits explicit approval from the connected human "
        "through the client's own UI -- an LLM cannot satisfy this on its "
        "own by passing an argument. Call qa_check and qa_preview_run "
        "first; writes still pass through the engine's own cost/mutation/"
        "secondary-resource safety gates on top of this."
    ),
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True),
)
async def qa_run_with_writes(
    project_dir: str,
    ctx: Context,
    environment: str | None = None,
    k: str | None = None,
    workers: int | None = None,
    profile: str | None = None,
    timeout_seconds: int = _DEFAULT_TIMEOUT_S,
) -> QARunResult:
    resolved = _resolve_existing_dir(project_dir)
    elicitation = await ctx.elicit(
        message=(
            f"An assistant is asking to run Govi Testing Engine against the project at "
            f"{resolved}, WITH writes approved -- this will send real "
            f"POST/PUT/PATCH/DELETE requests to the live target configured "
            f"in this project's qa.yaml. Approve?"
        ),
        schema=WriteApproval,
    )
    if elicitation.action != "accept" or not elicitation.data.approve_writes_against_live_target:
        raise QAError(
            "refusing to run with writes: the human did not approve this "
            f"elicitation (action={elicitation.action!r}). Nothing was run."
        )
    args = ["run", str(resolved), "--approve-writes"]
    if environment:
        args += ["--environment", environment]
    if k:
        args += ["-k", k]
    if workers:
        args += ["--workers", str(workers)]
    if profile:
        args += ["--profile", profile]
    result = _run_qa(args, timeout=timeout_seconds)
    return QARunResult(**result.model_dump(), artifacts=_run_artifacts(resolved))


# --------------------------------------------------------------------------
# 8. qa_report -- explain the latest (or a named) verified run.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Show and explain a completed run's outcome in plain terms -- the "
        "newest run under project_dir/runs/ by default, or a specific "
        "--run-dir. Reads an existing run; sends no requests of its own."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
)
def qa_report(project_dir: str, run_dir: str | None = None) -> QARunResult:
    resolved = _resolve_existing_dir(project_dir)
    args = ["report", str(resolved)]
    if run_dir:
        args += ["--run-dir", run_dir]
    result = _run_qa(args)
    target = Path(run_dir).expanduser().resolve() if run_dir else None
    return QARunResult(**result.model_dump(), artifacts=_run_artifacts(resolved, run_dir=target))


# --------------------------------------------------------------------------
# 9. qa_verify_run -- did anything in this report change after the fact?
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Verify a completed run bundle's evidence hashes -- confirms the "
        "report/results an assistant is about to cite are exactly what the "
        "engine wrote, not edited afterward. Reads an existing run; sends "
        "no requests."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
)
def qa_verify_run(run_dir: str) -> QAVerifyRunResult:
    resolved = _resolve_existing_dir(run_dir, label="run_dir")
    result = _run_qa(["verify-run", str(resolved)])
    return QAVerifyRunResult(**result.model_dump(), verified=result.exit_code == 0)


# --------------------------------------------------------------------------
# 10. qa_compare_runs -- did my change move anything?
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Compare two verified run bundles by stable test ID and flag what "
        "changed between them (status flips, drifted inputs). Useful after "
        "a fix: run again, then compare the old and new run directories. "
        "Reads two existing runs; sends no requests."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
)
def qa_compare_runs(older_run: str, newer_run: str) -> QACompareResult:
    older = _resolve_existing_dir(older_run, label="older_run")
    newer = _resolve_existing_dir(newer_run, label="newer_run")
    return QACompareResult(**_run_qa(["compare", str(older), str(newer)]).model_dump())


# --------------------------------------------------------------------------
# 11. qa_suggest_fixtures -- propose config for a HUMAN to review, never
#     auto-accepted.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Propose create-to-read resource fixtures from a local OpenAPI "
        "contract or existing project -- entirely offline, no writes to any "
        "API. Writes a review draft (resources.proposed.yaml by default); "
        "nothing is activated. A person (or `qa review-fixtures --accept`) "
        "must accept a proposal before it's used."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
)
def qa_suggest_fixtures(project_dir_or_spec: str, out: str | None = None) -> QASuggestFixturesResult:
    args = ["suggest-fixtures", project_dir_or_spec]
    if out:
        args += ["--out", out]
    result = _run_qa(args)
    out_path = Path(out).expanduser().resolve() if out else None
    if out_path is None:
        # Mirror the CLI's own default: resources.proposed.yaml beside the
        # project/spec argument.
        base = Path(project_dir_or_spec).expanduser().resolve()
        out_path = (base if base.is_dir() else base.parent) / "resources.proposed.yaml"
    proposed_path = str(out_path) if out_path.is_file() else None
    proposed_yaml = out_path.read_text(encoding="utf-8") if out_path.is_file() else None
    return QASuggestFixturesResult(
        **result.model_dump(),
        proposed_fixtures_path=proposed_path,
        proposed_fixtures_yaml=proposed_yaml,
    )


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
