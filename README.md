# VQA — API QA Engine

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

VQA reads a service's OpenAPI spec plus a small set of QA-authored YAML
files, and produces a deterministic, named suite of API tests — no
randomness, no AI involved at run time, the exact same input always
produces the exact same test list.

From the spec alone it automatically generates:

- **Happy-path, boundary, and missing-required-field checks** for every
  operation
- **Invalid-value checks** — wrong type, invalid enum member, null, empty
- **Idempotency checks** — call a mutating operation twice, expect the
  documented conflict the second time
- **Cross-tenant isolation checks** — can one tenant see another tenant's
  data
- **Transactional-integrity checks** — does a forced failure partway
  through a multi-step action leave anything orphaned/stuck
- **Malformed-body checks** — does a body that is not even valid JSON get a
  clean client error, instead of being accepted or crashing the server
- **Auth enforcement checks** — for any operation with a declared security
  requirement, is a request with no credentials, or with invalid ones,
  actually rejected (401/403) rather than silently accepted
- **Browser checks** — does a page load cleanly in a real browser, with no
  console errors, no failed requests, and no serious accessibility problems —
  plus your own declared UI cases (`fill` / `click` / `expect_text`) that assert
  *properties* of an AI product's answers, with `repeat` to measure flaky ones.
  `ui.login` signs in once per run, so a product that sits behind auth
  (most existing ones do) doesn't need every case to repeat its own login.
  `ui.devices` runs every check/case again per mobile viewport or browser
  engine you list, using Playwright's own built-in device names
- **Documented-example replay** — does the spec's own example request and
  response still hold

On top of that, you write your own business-rule test cases (in plain
YAML, not code) for anything the spec's structure alone can't express.
Every response is validated against the spec, results are written to a
standard Excel report, and a `plan.lock.json` baseline flags when the
compiled test list itself has drifted since you last reviewed it.

## Bootstrapping coverage on an app you didn't start from scratch

Two more commands, both deterministic — no AI, no network call to a model,
same "no randomness" guarantee as everything above:

- **`qa import-har <file.har>`** turns a recorded HAR file (exported from
  any browser's DevTools, Postman, or most proxies) into draft replay cases
  against your spec — a real request that happened, replayed, with its
  response checked against the spec's schema. Known-sensitive headers
  (`Authorization`, `Cookie`, API keys, …), and any query-string or body
  field with a sensitive name (`password`, `api_key`, `token`, …), are
  stripped before anything touches disk, never recorded.
- **`qa recon <url>`** crawls a live app — same-origin links only, and it
  never clicks a button, fills, or submits a form, so it's structurally
  incapable of changing anything on the real site — and writes a report of
  what it found (pages, forms, fields) for a person to read.

Both write to a staging folder, never straight into your project's real
`cases/` — you review what either one produced before it becomes a real
test. A recon report also pairs with `qa draft` (see
[`vqa-engine/docs/QA_DRAFT_DESIGN.md`](vqa-engine/docs/QA_DRAFT_DESIGN.md)),
the one place in this engine that *does* call a model — strictly to help
author a first draft of a test from a ticket, a screenshot, or a recon
report, always with the cost shown and your approval asked before it spends
anything, and never involved once a draft is reviewed and promoted into a
real test.

## What's in this repo

```
.
├── vqa-engine/                      <- the engine itself (the installable Python package)
│   └── docs/QA_ENGINEER_GUIDE.md    <- START HERE — plain-English guide for QA engineers
├── widget-qa-demo/                  <- a ready-to-run example QA project (practice API)
└── chat-qa-demo/                    <- a ready-to-run UI example (a deliberately flawed chat page)
```

## Where to start

- **New to this, or a QA engineer running it day to day:** read
  [`vqa-engine/docs/QA_ENGINEER_GUIDE.md`](vqa-engine/docs/QA_ENGINEER_GUIDE.md).
  It assumes no programming background, explains every unfamiliar term as it
  comes up, and walks through a complete working demo end to end.
- **Setting up the engine on a new machine, or working on the engine
  itself:** see [`vqa-engine/README.md`](vqa-engine/README.md) for
  installation, the package layout, and how to run its own test suite.

## Quick start

```bash
cd vqa-engine
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e .
playwright install

cd ../widget-qa-demo
qa lint .     # validate config, no requests sent
qa plan .     # see the full test list before anything runs for real
qa run .      # plan + execute + report
```

`qa` with no arguments prints a short built-in guide with the same three
commands.

## Design principles

- **Determinism over randomness.** No fuzzing, no seeded generators —
  every generated value traces back to the spec, your own QA data, or a
  fixed rule. Two runs of the same config always produce the same plan.
- **Never guess past the spec.** If the engine can't resolve a value from
  the spec, your data, or a configured fixture, the test is marked
  **Blocked** with the specific missing piece named — never a made-up
  value.
- **No AI required to run it.** Every check the engine performs is a
  deterministic rule over the spec and your config; nothing about running
  this tool depends on a language model.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to set up a dev environment,
run the test suite, and the PR process.

## License

[MIT](LICENSE)
