<!-- mcp-name: io.github.productsquad315-coder/vqa-engine-mcp -->

# Govi Testing Engine — MCP Server

Exposes the `qa` CLI (Govi Testing Engine, in the repo root) to an MCP client
(Claude Code, Claude Desktop, etc.) as **11 curated tools** — deliberately
not a 1:1 mirror of every CLI flag. The engine itself can execute real
POST/PUT/PATCH/DELETE requests against a live API, so this layer is built
around that risk rather than around CLI completeness.

## Design

- **Every tool but one is read-only or sends no request at all.** `qa_try`,
  `qa_new_project`, `qa_check`, `qa_coverage_confidence`, `qa_preview_run`,
  `qa_report`, `qa_verify_run`, `qa_compare_runs`, and `qa_suggest_fixtures`
  either read existing files or send nothing but safe GET/HEAD requests.
  `qa_run_readonly` executes the real plan with every mutating request
  blocked (`--read-only`), regardless of project config.
- **Exactly one tool can mutate a real target: `qa_run_with_writes`.** It is
  gated by **MCP elicitation**, not by an argument the calling model could
  just supply itself: before building any command, the tool calls
  `ctx.elicit(...)`, which the client is expected to present to the actual
  human through its own UI. Only an `accept` response with
  `approve_writes_against_live_target: true` lets the command run — a
  decline, a cancel, or a client with no elicitation support all refuse
  safely. This is on top of, not instead of, the engine's own
  `--approve-writes` flag and its three built-in safety gates (cost policy,
  mutation safety, secondary-resource policy) — a mutating request still
  has to clear those too.
- **Subprocess calls are list-args, never `shell=True`, always timed out.**
  `project_dir` is resolved to an absolute path and checked to exist before
  anything runs.
- **Every tool returns a typed Pydantic model (MCP structured content)**,
  not a dict. Clients get a real JSON Schema (`outputSchema`) to validate
  against instead of parsing text. Nested engine artifacts (plan, findings,
  coverage, preview) stay as open-ended objects within that schema — their
  shape is the engine's own and can grow independently of this server.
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
| `qa_preview_run` | No requests | Planned reads/writes/cleanup/rate risks — the last look before approving writes |
| `qa_run_with_writes` | **Yes — the only one** | Full run, gated by elicited human approval (not a model-supplied argument) |
| `qa_report` | No requests | Explain a completed run |
| `qa_verify_run` | No requests | Check a run bundle's evidence hashes weren't altered after the fact |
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

A client must support MCP **elicitation** to use `qa_run_with_writes` at
all; without it, that one tool always refuses (safe default), and every
other tool is unaffected.

## Verified

Driven with a real `mcp` Python client over stdio (not just imported):

- Tool listing, and that `outputSchema` is present on every tool (structured
  output).
- `qa_check` and `qa_preview_run` against a real project.
- `qa_run_readonly` against a real (if stale) target — correctly
  classifying a connection failure as a test/config issue rather than a
  false defect.
- `qa_run_with_writes` end to end on **both** elicitation outcomes: an
  `accept` response proceeds to build and run the command; a `decline`
  response refuses before any command is built.
- `qa_verify_run` against a real run bundle — confirmed `verified: true`
  with matching SHA-256 digests.

## Publishing readiness (official MCP Registry)

This package is **not yet published**. Status toward `mcp-publisher`
requirements (see `docs/registry-requirements.md` upstream):

- [x] `mcp-name: io.github.productsquad315-coder/vqa-engine-mcp` marker at
      the top of this README (the ownership-proof mechanism for a PyPI
      package with no `package.json`).
- [x] Draft `server.json` at the repo root (see there) — **not yet
      validated** against the registry (`mcp-publisher validate` needs
      network access this environment doesn't exercise against the real
      registry as part of this change).
- [ ] Package published to PyPI as `vqa-engine-mcp` — blocked on nothing
      technical, just a decision to publish.
- [ ] Underlying `vqa-engine` repo public, or namespace otherwise
      verifiable via `io.github.productsquad315-coder` — **the repo is
      currently private by choice**; `mcp-publisher login` (GitHub OAuth)
      and the namespace check both need that to be resolved first.
- [ ] `mcp-publisher publish server.json` actually run — not done.

Separately: the **Claude Connectors Directory** is a different, stricter
target than the open MCP Registry. Per Anthropic's own docs, it no longer
accepts local/stdio servers at all — it requires a remote,
OAuth 2.0-authenticated, production-hosted server. This server is local by
design (it shells out to a CLI and reads local project directories), so
listing it there would mean standing up a hosted HTTP wrapper around the
engine — a separate project, not a packaging step.
