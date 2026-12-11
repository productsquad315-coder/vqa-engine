# VQA Engine — MCP Server

Exposes the `qa` CLI (the VQA engine, in the repo root) to an MCP client
(Claude Code, Claude Desktop, etc.) as **9 curated tools** — deliberately
not a 1:1 mirror of every CLI flag. The engine itself can execute real
POST/PUT/PATCH/DELETE requests against a live API, so this layer is built
around that risk rather than around CLI completeness.

## Design

- **Every tool but one is read-only or sends no request at all.** `qa_try`,
  `qa_new_project`, `qa_check`, `qa_coverage_confidence`, `qa_report`,
  `qa_compare_runs`, and `qa_suggest_fixtures` either read existing files or
  send nothing but safe GET/HEAD requests. `qa_run_readonly` executes the
  real plan with every mutating request blocked (`--read-only`), regardless
  of project config.
- **Exactly one tool can mutate a real target: `qa_run_with_writes`.** It
  requires its `confirm` argument to be the *exact* literal string
  `I approve writes against a live target` — anything else is refused
  before any command is even built, let alone run. This is on top of, not
  instead of, the engine's own `--approve-writes` flag and its three
  built-in safety gates (cost policy, mutation safety, secondary-resource
  policy) — a mutating request still has to clear those too.
- **Subprocess calls are list-args, never `shell=True`, always timed out.**
  `project_dir` is resolved to an absolute path and checked to exist before
  anything runs.
- **Tool responses favor the engine's own structured artifacts** —
  `release-decision.json` (the headline verdict), `findings.json` (defects
  with confidence and evidence, capped at 20 per call), `coverage-confidence.json`
  (capped at 50 operations per call) — over raw stdout or the full
  per-check `results.json`. That's what lets an assistant reason about an
  outcome instead of just echoing a wall of text back to the user.

## Tools

| Tool | Can it touch a real target? | What it's for |
|---|---|---|
| `qa_try` | Read-only requests | Zero-setup first look at an API from its spec |
| `qa_new_project` | No requests | Scaffold a reviewable project from a spec |
| `qa_check` | No requests | Preflight: dependencies + config/spec validation + plan |
| `qa_coverage_confidence` | No requests | What's covered / blocked / unknown, and why |
| `qa_run_readonly` | Read-only requests | Run the real plan with writes blocked |
| `qa_run_with_writes` | **Yes — the only one** | Full run, gated by an exact confirmation phrase |
| `qa_report` | No requests | Explain a completed run |
| `qa_compare_runs` | No requests | Diff two verified runs by stable test ID |
| `qa_suggest_fixtures` | No requests | Propose fixture config for a human to review (never auto-accepted) |

## Install

From the repo root, into the **same** virtualenv:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .                 # the vqa-engine package itself (provides `qa`)
pip install -e mcp-server         # this MCP server
```

## Run it

Standalone (stdio transport):

```bash
vqa-mcp
# or: python mcp-server/server.py
```

### Claude Code / Claude Desktop config

```json
{
  "mcpServers": {
    "vqa-engine": {
      "command": "/absolute/path/to/.venv/bin/vqa-mcp"
    }
  }
}
```

## Verified

Before committing this server, it was driven with a real `mcp` Python
client over stdio (not just imported): tool listing, `qa_check` against a
real project, `qa_run_readonly` against a real (if stale) target —
correctly classifying a connection failure as a test/config issue rather
than a false defect — and `qa_run_with_writes` with a deliberately wrong
`confirm` string, which was refused before any command ran.
