"""MCP server wrapping the `qa` CLI (the VQA engine) as a set of safe,
curated tools -- not a 1:1 mirror of every CLI flag.

Design rules (see mcp-server/README.md for the rationale):

- Every call to `qa` goes through _run_qa(): list args, never shell=True,
  always a timeout, always an absolute, existence-checked project_dir.
- Nothing here guesses at a project the user hasn't pointed it at, and
  nothing here invents a value the underlying engine itself would refuse
  to invent -- this layer is a safety-preserving transport, not a second
  opinion on top of the engine's own rules.
- Exactly one tool (`qa_run_with_writes`) can send a mutating request to a
  real target, and it is gated twice: the CLI's own `--approve-writes`
  flag, AND a literal confirmation phrase this server checks itself
  before it will even build that command line. Every other tool either
  sends no request at all, or sends read-only requests only.
- Tool outputs favor the engine's own structured artifacts (release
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

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

mcp = MCPServer(
    name="vqa-engine",
    title="VQA Engine",
    description=(
        "Deterministic REST/OpenAPI contract-testing engine. Generates and "
        "runs API tests from an OpenAPI/Swagger spec -- no AI, no randomness "
        "at run time -- with safety gates (read-only by default, writes "
        "require explicit approval) before anything touches a real target."
    ),
    version="0.1.0",
)

_DEFAULT_TIMEOUT_S = 300
_CONFIRM_PHRASE = "I approve writes against a live target"


class QAError(ToolError):
    """A clear, already-explained failure -- surfaced to the model as
    `is_error=True` with this message, never a generic crash string."""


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


def _run_qa(args: list[str], *, cwd: Path | None = None, timeout: int = _DEFAULT_TIMEOUT_S) -> dict[str, Any]:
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
    return {
        "command": f"qa {' '.join(args)}",
        "exit_code": completed.returncode,
        "stdout": completed.stdout.strip(),
        "stderr": completed.stderr.strip(),
    }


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


def _run_artifacts(project_dir: Path, run_dir: Path | None = None) -> dict[str, Any]:
    """The small, structured subset of a run's output an assistant actually
    needs to reason about the result: the headline decision, the findings
    (defects, with confidence and evidence), and the manifest. Deliberately
    leaves out results.json (the full per-check log) and the Excel report --
    those are for a human opening the file, not for this tool's response.
    """
    target = run_dir or _latest_run_dir(project_dir)
    if target is None:
        return {"run_dir": None, "note": "no run folder found under project_dir/runs/"}
    findings = _load_json(target / "findings.json")
    if isinstance(findings, dict) and isinstance(findings.get("findings"), list):
        findings = {**findings, "findings": findings["findings"][:20]}
    return {
        "run_dir": str(target),
        "release_decision": _load_json(target / "release-decision.json"),
        "findings": findings,
        "run_manifest": _load_json(target / "run-manifest.json"),
    }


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
def qa_try(spec: str, url: str | None = None, dir: str | None = None) -> dict[str, Any]:
    args = ["try", spec, "--yes"]
    if url:
        args += ["--url", url]
    if dir:
        args += ["--dir", dir]
    result = _run_qa(args)
    project_dir = Path(dir).expanduser().resolve() if dir else Path.cwd() / "vqa-try"
    if project_dir.is_dir():
        result["artifacts"] = _run_artifacts(project_dir)
    return result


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
) -> dict[str, Any]:
    args = ["new", spec, "--dir", project_dir]
    if url:
        args += ["--url", url]
    if environment:
        args += ["--environment", environment]
    if force:
        args.append("--force")
    return _run_qa(args)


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
) -> dict[str, Any]:
    resolved = _resolve_existing_dir(project_dir)
    args = ["check", str(resolved)]
    if environment:
        args += ["--environment", environment]
    if profile:
        args += ["--profile", profile]
    result = _run_qa(args)
    result["plan"] = _load_json(resolved / "plan.json")
    return result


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
def qa_coverage_confidence(project_dir: str, environment: str | None = None) -> dict[str, Any]:
    resolved = _resolve_existing_dir(project_dir)
    args = ["coverage-confidence", str(resolved)]
    if environment:
        args += ["--environment", environment]
    result = _run_qa(args)
    coverage = _load_json(resolved / "coverage-confidence.json")
    if isinstance(coverage, dict) and isinstance(coverage.get("operations"), list):
        ops = coverage["operations"]
        coverage = {**coverage, "operations": ops[:50], "operations_truncated": len(ops) > 50, "operations_total": len(ops)}
    result["coverage_confidence"] = coverage
    return result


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
) -> dict[str, Any]:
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
    result["artifacts"] = _run_artifacts(resolved)
    return result


# --------------------------------------------------------------------------
# 6. qa_run_with_writes -- the ONE tool that can mutate a real target.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Run the FULL test plan, including POST/PUT/PATCH/DELETE requests "
        "against the real target. This is the only tool in this server "
        "that can change data on a live system. It requires confirm to be "
        "the exact phrase: 'I approve writes against a live target' -- a "
        "guess or a boolean will be refused before any command runs. Call "
        "qa_check and ideally qa_run_readonly first; writes still pass "
        "through the engine's own cost/mutation/secondary-resource safety "
        "gates on top of this."
    ),
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True),
)
def qa_run_with_writes(
    project_dir: str,
    confirm: str,
    environment: str | None = None,
    k: str | None = None,
    workers: int | None = None,
    profile: str | None = None,
    timeout_seconds: int = _DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    if confirm != _CONFIRM_PHRASE:
        raise QAError(
            f"refusing to run with writes: `confirm` must be exactly {_CONFIRM_PHRASE!r}. "
            "Nothing was run."
        )
    resolved = _resolve_existing_dir(project_dir)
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
    result["artifacts"] = _run_artifacts(resolved)
    return result


# --------------------------------------------------------------------------
# 7. qa_report -- explain the latest (or a named) verified run.
# --------------------------------------------------------------------------
@mcp.tool(
    description=(
        "Show and explain a completed run's outcome in plain terms -- the "
        "newest run under project_dir/runs/ by default, or a specific "
        "--run-dir. Reads an existing run; sends no requests of its own."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
)
def qa_report(project_dir: str, run_dir: str | None = None) -> dict[str, Any]:
    resolved = _resolve_existing_dir(project_dir)
    args = ["report", str(resolved)]
    if run_dir:
        args += ["--run-dir", run_dir]
    result = _run_qa(args)
    target = Path(run_dir).expanduser().resolve() if run_dir else None
    result["artifacts"] = _run_artifacts(resolved, run_dir=target)
    return result


# --------------------------------------------------------------------------
# 8. qa_compare_runs -- did my change move anything?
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
def qa_compare_runs(older_run: str, newer_run: str) -> dict[str, Any]:
    older = _resolve_existing_dir(older_run, label="older_run")
    newer = _resolve_existing_dir(newer_run, label="newer_run")
    return _run_qa(["compare", str(older), str(newer)])


# --------------------------------------------------------------------------
# 9. qa_suggest_fixtures -- propose config for a HUMAN to review, never
#    auto-accepted.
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
def qa_suggest_fixtures(project_dir_or_spec: str, out: str | None = None) -> dict[str, Any]:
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
    if out_path.is_file():
        result["proposed_fixtures_path"] = str(out_path)
        result["proposed_fixtures_yaml"] = out_path.read_text(encoding="utf-8")
    return result


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
