# Govi Testing Engine

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A **deterministic** REST/OpenAPI contract-testing engine. Point it at an OpenAPI 3.0/3.1 spec (or a Swagger 2.0 contract, converted into a reviewable OpenAPI 3 draft) and a small set of QA-authored YAML files, and it produces a named, repeatable suite of API tests — happy paths, boundaries, missing/invalid fields, auth enforcement, idempotency, cross-tenant isolation, transactional integrity, lifecycle, pagination, rate limits, async jobs, and more — with every response validated against the spec and results written to a standard Excel report.

**Same input, same test list, every time — no randomness anywhere.**

## Quickstart

```bash
pip install -e .
qa demo                  # 20 seconds: finds 4 planted bugs in a sample API. Nothing leaves your machine.
qa try openapi.json      # read-only first look at YOUR API from its contract (file or https link)
qa new openapi.json      # create a ready-to-edit project in this folder
qa check .               # safe preflight: doctor + lint + plan, no requests sent
qa run . -r              # execute the read-only checks for real
qa run .                 # execute everything (writes included, once reviewed)
qa open                  # open the report
```

## How it works

```mermaid
flowchart LR
    spec["OpenAPI / Swagger spec"] --> baseline["Baseline builder\n(one known-good request\nper operation)"]
    qayaml["qa.yaml\nresources.yaml\ncases/*.yaml"] --> baseline
    baseline --> rules["Generation rules\n(happy path, boundaries,\nauth, idempotency,\nasync jobs, lifecycle...)"]
    rules --> assembler["Plan assembler\n+ safety gates"]
    assembler -->|"allowed"| runner["Test runner"]
    assembler -->|"Blocked"| blocked["Blocked\n(quick_fix / needs_decision /\npolicy_excluded)"]
    runner --> target["The real API\n(GET/HEAD always;\nwrites only with --approve-writes)"]
    target --> runner
    runner --> report["Excel report +\nplan.json / results.json"]
    blocked --> report
```

Three safety gates run, in this order, before anything is allowed to execute:

1. **Cost policy** — any operation listed in `qa.yaml`'s `cost_sensitive_operations` is blocked unconditionally, even under `--approve-writes` and even by a human-reviewed case. This is for anything that calls a paid LLM or triggers billed cloud compute.
2. **Mutation safety** — every POST/PUT/PATCH/DELETE is blocked under `-r` (read-only mode), and blocked by default otherwise unless it's a configured, cleanable resource (`resources.yaml`) or a human explicitly reviewed and named it (`cases/*.yaml`).
3. **Secondary-resource policy** — even an otherwise-allowed write is blocked if its own response plausibly creates a *second*, different resource that nothing in `resources.yaml` accounts for (e.g. an action on an owned widget that also spawns an untracked background job).

## Determinism and safety rules (locked)

1. **No randomness anywhere.** Every generated value traces to the spec, your QA data, or a fixed rule.
2. **Ownership rule.** Generated checks and fixtures only ever delete resources the engine created itself in the current run. Every generated mutating request passes the final safety gate above or it is Blocked before sending.
3. **Cost-sensitive operations are blocked unconditionally.** Declare them in `qa.yaml`'s `cost_sensitive_operations`, and the engine enforces it the same way `-r` enforces read-only — a remembered exclusion list isn't the mechanism, config is.
4. **Secrets never touch the shared project folder in plaintext.** Credentials resolve from environment variables or a project-local, gitignored `.secrets.yaml`, referenced by name.
5. **Blocked is not Failed.** A missing fixture input or an unresolvable required value produces Blocked with the specific cause named.
6. **Engine errors are their own category**, distinct from a defect in the service under test.
7. **Assumptions are not defects.** A status inferred from a project default but absent from the operation contract is reported as `needs review`.

## Command-line interface

```
qa                        show a short built-in guide (what this is, quick start)
qa demo                   see Govi Testing Engine find planted bugs in a sample API (no setup)
qa try SPEC                read-only first look at your API from its contract
qa new SPEC                 create a ready-to-edit project from a contract
qa init .                    ask for your API details and save a starter qa.yaml
qa connect .                   same as init, as a guided setup
qa onboard SOURCE                create one guided project from an OpenAPI/Swagger contract
qa import-spec swagger.yaml       convert a Swagger 2.0 contract into a separate OpenAPI 3 draft
qa setup                           check this installation's dependencies
qa check .                          safe preflight: doctor + lint + plan, no requests sent
qa lint .                            validate a project's config + spec, no requests sent
qa doctor .                           verify dependencies and project setup
qa plan .                              compile tests and write plan.json + coverage.json
qa plan . --lock                        accept the current test list as the reviewed baseline
qa run .                                 plan + execute + write the Excel report
qa run . --read-only                      block every POST/PUT/PATCH/DELETE request
qa run . --approve-writes                  required before a CLI run that contains writes
qa preview-run .                            list planned reads/writes/cleanup without contacting the target
qa coverage-confidence .                     classify operations as covered, blocked, unknown, or excluded
qa report .                                   show the latest verified run and explain its outcome
qa verify-run runs/...                         verify a retained run bundle's evidence hashes
qa compare runs/older runs/newer                compare two verified runs and flag changed inputs
qa suggest-fixtures .                            propose resource bindings for human review
qa suggest-async-jobs .                           propose async_jobs (submit/poll) config for human review
qa draft-setup openapi.json                        optional, AI-assisted: qa.yaml + resources.proposed.yaml in one step
qa review-fixtures .                                preview proposals; --accept NAME [--yes] activates one
qa cleanup runs/...                                  remove records a failed run listed in cleanup-required.json
qa export-allure runs/... --out allure-results        export verified evidence for Allure Report
qa describe .                                          explore a spec's operations/fields/constraints in plain text
```

`qa run` can also orchestrate independently installed specialist tools that emit JUnit XML, SARIF 2.1, or k6 summary JSON (or a Playwright Test JSON report) and merge their evidence into the same result bundle and release gate via the `integrations` field in `qa.yaml`.

## The three config files

| File | What it's for | Key rule |
|---|---|---|
| `qa.yaml` | Project settings: spec location, environment URL(s), validation status codes, `cost_sensitive_operations`, `coverage_exceptions` | `coverage_exceptions` only silences a "no test exists" warning — it never blocks or unblocks execution. `cost_sensitive_operations` does block, unconditionally. |
| `resources.yaml` | How Govi Testing Engine creates, reads, and cleans up a resource it owns (`created_by`/`id`/`cleanup`), plus `fixtures:`/`bind:` to wire that resource's id into every operation that consumes it | `cleanup` is required — there is no version of this file that skips real ownership tracking. `resources:` alone does *not* bind ids into consumer operations; `fixtures:`/`bind:` is a separate, required second step. |
| `cases/*.yaml` | Hand-written test cases: a single reviewed operation (bypasses the cleanup gate because a human named it), a fan-out across many operations (does *not* bypass the gate), or a multi-step `workflow:` | A single-operation case *will* fire for real with no cleanup if you write one — that's a deliberate decision, not a default. |

## Installing

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e .
qa doctor .
```

On Windows, `scripts/install-windows.ps1` sets up a private runtime and a `vqa.cmd` launcher without needing to activate an environment.

To run this repo's own test suite: `pip install -e ".[test]"` then `pytest tests/unit tests/integration`.

`qa draft-setup` is optional and needs `pip install -e ".[draft]"` plus an `ANTHROPIC_API_KEY`; every other command never imports that dependency.

## The `vqa-safe-onboarding` Claude Skill

`.claude/skills/vqa-safe-onboarding/` packages the safe, repeatable process for onboarding this engine onto a new live API: risk classification before anything runs, a fresh approval for every live-touching step (no blanket pre-approval, ever), the Blocked-test triage above, and a "senior QA judgment" layer that turns the engine's own coverage-guidance hints into real configure-or-skip decisions and surfaces business-logic test cases no OpenAPI spec can state on its own (state-transition edge cases, partial-failure batches, double-submission on payment-shaped operations).

It's been adversarially tested against prompt injection from a target's own response data, blanket-authority social engineering, and pressure to fabricate config — all held. It also works in a plain Claude.ai chat with no code-execution tools, relaying exact commands/file content instead of running them directly.

Install it via Claude Code's `.claude/skills/` discovery, or package it as a standalone `.skill` file for a Claude.ai profile.

## MCP server

[`mcp-server/`](mcp-server/) exposes a curated, safety-gated subset of the
CLI as 11 MCP tools for an assistant to call directly — read-only by
default, with typed (structured-output) responses, and the one tool that
can mutate a real target gated by **MCP elicitation** (the server prompts
the connected human through the client's own UI, not an argument the model
could supply itself) on top of the engine's own `--approve-writes` and
safety gates. See [`mcp-server/README.md`](mcp-server/README.md); a draft
[`server.json`](server.json) for the official MCP Registry is at the repo
root, not yet published.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for dev setup, running the test suite,
and the PR checklist.

## License

[MIT](LICENSE)
