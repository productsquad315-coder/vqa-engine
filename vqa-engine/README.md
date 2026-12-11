# vqa-engine

The API QA engine: reads an OpenAPI 3.0/3.1 spec plus a small set of
QA-authored YAML files, and produces a deterministic, named suite of API
tests, with results written to a standard Excel report.

No CI is required to use it — the engine runs from any Windows/macOS/Linux
machine with Python. Dependencies are pinned to exact versions in
`pyproject.toml` because the determinism guarantee (same input, same test
list, every time) depends on them.

## For QA engineers: how to actually run this

**[docs/QA_ENGINEER_GUIDE.md](docs/QA_ENGINEER_GUIDE.md)** — a plain-English,
step-by-step guide with no assumed programming background: setup, a working
demo project you can run immediately (`../widget-qa-demo/`), how to read the
Excel report, troubleshooting, and an FAQ.

## Installation

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e .
playwright install
pip install -e ".[test]"   # only needed to run this repo's own test suite
pytest
```

## Command-line interface

```
qa                  show a short built-in guide (what this is, quick start)
qa lint .            validate a project's config + spec, no requests sent
qa plan .            compile and print the test list
qa plan . --lock      accept the current test list as the reviewed baseline
qa run .              plan + execute + write the Excel report (the daily command)
qa run . --workers N  same, but N tests at a time instead of one at a time
qa describe .          explore a spec's operations/fields/constraints in plain text
```

## Package layout

```
src/vqa/
├── config/          qa.yaml, resources.yaml, cases/*.yaml — Pydantic models + loader
├── contract/         openapi-core wrapper: load a spec, expose a flat operations list
├── baseline/          builds one valid request per operation (value precedence, provenance)
├── rules/              one module per generation rule (G1 happy path -> G10 doc-example replay)
├── ui/                step parsing/validation for declared browser cases
├── plan/                assembles rule output into the ordered, ID'd test list; plan.lock.json diffing
├── execution/            Playwright transport, fixture/precondition builder, binding resolver, redaction
├── validation/            pure assertion functions: contract check, expectation matcher, latency, etc.
├── results/                result model + results.json writer
├── reporting/               fills the Excel report (Dashboard, Test Cases, Bug Tracking, ...)
└── pytest_plugin/            turns plan entries into pytest items; Blocked -> structured skip
```

## Generation rules

| Rule | Checks |
| --- | --- |
| G1 | Happy path — one valid request per operation |
| G2 | Boundaries — just below/at/above every min/max constraint |
| G3 | Missing required fields, one at a time |
| G4 | Contract check — every response validated against the spec (runs on every test, not a standalone rule) |
| G5 | Latency — recorded always, fails only if a threshold is configured |
| G6 | Invalid value — wrong type, invalid enum member, null, empty |
| G7 | Cross-tenant isolation (opt-in per resource) |
| G8 | Idempotency / repeat-action (opt-in via `idempotency_conflict_status`) |
| G9 | Partial-failure / transactional integrity (opt-in per fixture) |
| G10 | Documented-example replay |
| G11 | Error envelope contract (opt-in via `error_envelope_schema`) |
| U1-U4 | Browser checks per page: loads, no console errors, no failed requests, accessible (needs a `ui:` section; see the guide) |
| G12 | Malformed body -- a body that is not valid JSON must be rejected with a 4xx, not accepted or crashed on |

See `docs/QA_ENGINEER_GUIDE.md` §7 for how to configure the opt-in rules on
a real project.

## Determinism and safety rules (locked)

1. **No randomness anywhere.** Every generated value traces to the spec,
   your QA data, or a fixed rule.
2. **Ownership rule.** The engine only ever deletes resources it created
   itself in the current run.
3. **Secrets never touch the shared project folder in plaintext.**
   Credentials resolve from environment variables or a project-local,
   gitignored `.secrets.yaml`, referenced by name.
4. **Blocked is not Failed.** A missing fixture input or an unresolvable
   required value produces Blocked with the specific cause named — never a
   false Fail, and never a guessed value.
5. **Engine errors are their own category**, distinct from a defect in the
   service under test.
