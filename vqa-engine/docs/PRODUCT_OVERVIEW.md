# VQA — Product Overview

*Maintained by: Yogalakshmi (product owner). Last updated: 2026-10-07 (the commit that
fixed four bugs found during a full adversarial QA assessment). This file is the one place that should always answer
"what is this, why does it exist, where does it stand, and what's next" — update it
whenever the answer to any of those four questions changes, not just when someone
remembers to.*

---

## In one sentence

VQA tests a web app or API the boring, reliable way — by running the same checks every
time and getting the same answer every time — instead of the expensive, flaky way of
asking an AI to "test this" fresh each run.

## The problem this solves

Two groups of people run into the same wall today, from opposite directions.

**QA engineers testing AI products** (chatbots, RAG systems, AI agents) have a specific
pain: how do you write a test for something that's allowed to phrase its answer
differently every time? A traditional test that checks for an exact string breaks
constantly. The usual fallback — "ask another AI to judge if the answer was good" — is
slow, costs money on every single run, and can itself be wrong. Most teams end up with
either no automated testing for the AI parts of their product, or a flaky test suite
nobody trusts.

**QA engineers testing ordinary APIs and web apps** have a different pain: writing the
same category of test by hand, over and over, for every endpoint and every field — does
a required field actually get rejected when it's missing, does an invalid value get a
clean error, does deleting something twice behave sensibly, does the page have an
accessibility problem. It's necessary work, and it's repetitive enough that a computer
should be doing most of it from the spec alone.

VQA solves both by drawing a hard line between two kinds of work:

- **Checking that software behaves correctly, structurally** — does this field reject
  bad input, does this page load without errors, does this response match its own
  documented shape — is something a computer can do perfectly, for free, forever, with
  zero randomness. VQA generates this entire layer automatically from an API's OpenAPI
  spec, and runs it with no AI involved at all.
- **Judging whether an AI's actual answer was good** is a genuinely different kind of
  question, and VQA doesn't pretend otherwise. What it offers instead: checks that an
  answer has the right *properties* (contains the right fact, doesn't leak a secret, is
  valid JSON) without demanding exact wording, and a `repeat` mechanism that runs the same
  question many times to turn "it feels flaky" into an actual number ("passed 7/10 runs").

The one place VQA *does* call a model is authoring, not judging — turning a ticket into a
first draft of a test, which a person then reviews once. See [`qa draft`](#the-one-ai-feature-qa-draft)
below.

## Product vision

**Every team shipping an AI-powered product, or any API/web product, should be able to get
a trustworthy, repeatable test suite without writing most of it by hand — and without
paying an AI to re-derive the same answer on every single run.**

Three principles that won't change as this grows:

1. **Deterministic by default.** Running the same project twice produces the exact same
   test list and, against an unchanged target, the exact same results. If something
   needs AI to work, that is the exception, clearly labeled, never the default path.
2. **Everything is plain YAML, not code.** A QA engineer who isn't a programmer can read
   and write a test case. Nothing requires learning a scripting framework.
3. **A report a non-technical stakeholder can actually use.** The output is a structured
   Excel workbook with a one-page dashboard, not a wall of console text only an engineer
   can parse.

## Who this is for

- A **QA engineer** on a team building an AI product (chatbot, agent, RAG system) who
  needs to test the plumbing around the AI (does the API reject bad input, does the page
  work) without hand-writing it, *and* needs a sane way to test the AI parts without
  inventing a model-judging pipeline from scratch.
- A **QA engineer** on an ordinary API or web team who wants the repetitive 80% of test
  writing (boundaries, missing fields, invalid values, accessibility) generated for free,
  so their own time goes to the business-specific 20% that actually needs a human's
  judgment.
- A **QA lead or engineering manager** who wants every engineer on the team producing the
  same report format, not six different homemade spreadsheets.

## What it is today (current status)

Two layers, one of which is 100% deterministic and the other is an explicit, opt-in
exception.

### The deterministic engine (no AI, ever)

Point it at an OpenAPI spec and/or a web page, and it runs:

| Area | What it checks |
|---|---|
| API — generated automatically | Happy path, boundary values, missing required fields, invalid values (wrong type/enum/null/empty), malformed (not-even-valid-JSON) bodies, auth enforcement (a declared security requirement is actually checked, not silently ignored), idempotency (repeat a mutating call), cross-tenant isolation, transactional integrity after a forced failure, and replay of the spec's own documented examples |
| API — hand-written | Business rules in plain YAML (`cases/*.yaml`) for anything the spec's shape alone can't express |
| API — generated from recorded traffic | `qa import-har` turns a recorded HAR file (exported from browser DevTools, Postman, a proxy) into draft replay cases against the project's own spec — deterministic, no AI, for bootstrapping coverage on an app you didn't write the tests for from scratch |
| Browser — generated automatically (zero authoring) | For every declared page: does it load, is the console clean, do all requests succeed, is it free of serious accessibility problems (via axe-core) |
| Browser — hand-written | Declared UI flows (`fill`, `click`, `expect_text`, …) including accessibility checks run *mid-flow*, not just at page load, and a `repeat`/`min_pass` mechanism for flaky AI answers. Any step can add `frame` to reach inside an iframe (Playwright's own `frame_locator`), and `ui.settle_ms` tunes how long a streamed AI answer is given to stop changing before a text assertion judges it |
| Browser — mobile viewport / multi-browser | `ui.devices` (a list of Playwright's own built-in device names, e.g. `"iPhone 13"`, `"Desktop Firefox"`) runs every page check and declared case once per listed device, each with its own device-suffixed test_id. Unset (the default) is unchanged: one headless Chromium Desktop run, no suffix |
| Browser — session reuse | `ui.login` signs in once per run — the common shape of an *existing* product, almost always behind auth — so no declared case has to repeat its own login steps; a broken login Blocks every check with the exact step that failed, not a confusing unrelated failure downstream. A case (or, for the zero-authoring checks, a page via `ui.anonymous_pages`) can opt out with `anonymous: true` to see the logged-out view in the same run, unaffected even if the login itself fails. Under `--workers N`, every worker coordinates over one shared session instead of each logging in independently |
| Browser — failure artifacts | A screenshot on every failure by default; `ui.video` / `ui.trace` opt in to a Playwright video / full Playwright trace too — only the failing run's is ever kept (a passing one is discarded), linked from the report the same way |
| Reporting | A standard Excel workbook — Dashboard, Test Cases, Bug Tracking, Commitments Coverage — generated fresh every run, never hand-edited |
| Drift detection | `plan.lock.json` flags when the *compiled test list itself* has changed since it was last reviewed (a new field appeared, a rule now applies differently) |
| CI integration | `qa run`'s exit code is 0 only if every test Passed, so any CI system can already just run it and fail the build. `--junit-xml` additionally writes pytest's own JUnit XML, for a CI system that displays individual results natively. [`.github/workflows/qa-demo.yml`](../../.github/workflows/qa-demo.yml) is a complete, working GitHub Actions example |

**Verified against:** two in-repo demo projects (a widget API, a deliberately-flawed
chat app with five planted content defects and three accessibility defects), one external
real-world site (TodoMVC), one real external API behind an AWS API Gateway
deployment, and one public demo API (Swagger's Petstore) — each of the three real
external targets surfaced genuine bugs in the engine itself (all fixed and committed
with regression tests, not just worked around): two from the AWS Gateway target, and
one from Petstore (a non-JSON response body stored as raw bytes crashed `results.json`
for the *entire run* at teardown — every other test's result lost with it; fixed at
the source, plus a defense-in-depth fallback so one bad value can never again take the
whole run down). A separate adversarial pass aimed at the newest features (`ui.login`,
`qa recon`) found two more real bugs the same way — see "By the numbers" below.

### Adversarial QA findings (full-engine assessment)

A full "try to break it, prove everything, invent nothing" pass against the engine as a
whole (not just the newest features) found and fixed four more real bugs, all with
regression tests:

- **Silent zero auth-enforcement coverage.** The Coverage Gate only checks that an
  operation has *some* test, so an operation whose spec doesn't declare a security
  scheme got zero G13 (auth-enforcement) tests with no warning anywhere — confirmed by
  planting a fail-open auth bug in the demo API and watching it go uncaught by
  auto-generated tests (a hand-written declared case still caught it). `qa lint` now
  names exactly which operations have no declared security requirement.
- **Run-folder name collisions silently destroyed a previous run's report.** Two
  `qa run`s within the same minute landed in the identical `runs/` folder name and the
  second one overwrote the first's `results.json`/Excel report with zero warning.
  Folder names now carry seconds (matching `qa import-har`'s own folder-naming
  convention), and a genuine collision gets a numbered suffix instead of ever
  overwriting anything.
- **A syntactically invalid YAML file crashed with a raw traceback.** Every other kind
  of config mistake in this engine reports cleanly; a YAML *syntax* error (as opposed to
  a valid-YAML-but-wrong-shape error, which was already handled) wasn't caught anywhere
  in `qa.yaml`/`resources.yaml`/`cases/*.yaml`/`ui_cases/*.yaml`/`commitments.yaml`/
  `.secrets.yaml`/`data/*.yaml`. All now report the same way every other config problem
  does.
- **A reserved-but-unused `"Not Executed"` status had no caller.** Harmless (it could
  never actually appear in a report), but documented as reserved rather than live so it
  isn't mistaken for exercised behavior.

One additional finding did **not** get a code change: the G9 transactional-integrity
check (`rules/partial_failure.py`) was reviewed and found to verify recovery via a
**retry** of the failed operation, not a direct re-query of the resource's state —
meaning a side effect that doesn't block a plain retry (an orphaned child record, say)
could in principle go undetected. This was **not** demonstrated against a real target,
so it's tracked as an open question on the roadmap, not reported as a confirmed bug —
see below.

### The one AI feature: `qa draft`

The single place in this engine that calls a model, and it only authors — it never
judges, never runs anything, and never touches the live `ui_cases/` folder directly.

You give it a ticket (or just type a description) plus anything else you have — a PRD,
a screenshot, a sample API response, an existing spec. It reads all of it, tells you
**exactly how many files it read and what the call will cost before it spends anything**,
and comes back with a draft test plan: acceptance criteria, open questions it couldn't
answer on its own (and refuses to guess on), and a first-draft test file. You review that
draft like you'd review a colleague's pull request, and only then does a second, separate
command (`qa draft-promote`) make it a real test. From that point on, it is exactly like
every other test in the project — no AI involved in running it, ever again.

For the one case `qa draft` can't start from on its own — a live app with no ticket and
nothing to attach, just a URL — `qa recon <url>` feeds it. Recon is **not** a second AI
feature: it's a deterministic crawl (same Playwright/Chromium machinery as the browser
checks) that follows real `<a href>` links only, same-origin, with hard page/depth caps —
it never clicks a button, fills, or submits a form, so it's structurally incapable of
mutating anything on a live app. It writes a report plus a screenshot per page to disk;
a person reviews that, then hands it to `qa draft --context` like any other file, hitting
the same cost-disclosure/approval gate as always.

### By the numbers (as of this document)

- 635+ automated tests covering the engine itself, all currently passing
- 13 kinds of automatically-generated API checks, 4 kinds of automatically-generated
  browser checks
- 9 real bugs found and fixed in the engine this cycle, each with its own regression
  test: 2 via real-world use against an external AWS Gateway-hosted API, 1 via
  real-world use against a public demo API (Swagger Petstore), 2 via a deliberate
  adversarial pass against the newest features (a `ui.login` session-save failure that
  silently corrupted every later test in the run, and a `qa recon` redirect that
  misattributed a login page's content to whatever protected page redirected there),
  and 4 via a full adversarial QA assessment aimed at the engine as a whole (see
  "Adversarial QA findings" below)
- 0 required dependencies on any AI SDK for the core engine — `anthropic` is only
  installed if you choose to use `qa draft`

## What this is not (yet), honestly

- No shared dashboard across multiple runs or projects — each run produces its own Excel
  file.
- No judgment of whether an AI's answer is actually *good* — only whether it has the
  properties you declared (contains X, doesn't contain Y, is valid JSON). A model-graded
  "is this answer helpful" layer is a deliberate non-goal for now, not an oversight — see
  roadmap.
- No public release yet — no published package, no license chosen, no public repository.

## How this compares to similar tools

A short, honest placement — full detail isn't needed here, just enough to know when VQA
is (and isn't) the right tool:

| Tool | What it's for | How VQA relates |
|---|---|---|
| **Schemathesis** | Property-based fuzzing of an OpenAPI spec | Similar generation idea for the API side; VQA adds the browser layer, the AI-answer-property checks, and the plain-English Excel report on top |
| **Promptfoo** | Prompt/model regression testing (`--repeat`, compare prompt versions) | A narrower, complementary tool focused purely on prompt evaluation; VQA covers the surrounding product (API + UI), not just the prompt |
| **DeepEval** | LLM-output quality metrics, needs a judge model | This *is* the "does AI judge AI" layer VQA deliberately stays out of by default; could sit alongside VQA for teams that want it |
| **QAForge** (github.com/mdrasul/qaforge) | An 8-agent prompt pipeline for GitHub Copilot that manually re-derives checks (including API contract checks) via an LLM on every run | Reviewed in detail during this project — it re-does by LLM call what VQA already does for free, deterministically, via schema validation. See [design notes below](#links--further-reading) |
| **Keploy** (github.com/keploy/keploy) | Records real API traffic via eBPF and replays it offline as regression tests + mocks — no spec needed | Reviewed in detail; its eBPF capture is Linux-only and out of scope, but the record-and-replay *idea* is now in VQA as `qa import-har` (HAR file → draft replay cases against the project's own spec), deterministic, no AI |

## Roadmap

Organized by how soon it's realistic, not by priority alone — a "Later" item isn't less
important, just bigger or waiting on a decision.

### Now / next up for discussion
- **Pick a license** for the public repo. Nothing is published without this decided.
- **A second, noisier real-world UI target** beyond TodoMVC, to keep stress-testing the
  browser layer against sites VQA wasn't written to expect. Attempted from this
  development environment and blocked: the sandbox this was built in lets a plain HTTP
  client (and Playwright's own `APIRequestContext`, which is how the API-side real-world
  testing above actually ran) reach the open internet, but a launched Chromium/Firefox/
  WebKit *browser* process can't reach anything outside localhost here. Needs either a
  different environment or someone running it themselves.
- **A real end-to-end test of `qa draft`** against a live model call (deliberately not
  done yet — it's a real, disclosed spend, waiting on a go-ahead).
- **Verify (or dismiss) whether G9 can miss an orphaned side effect.** `rules/
  partial_failure.py`'s recovery check is a retry of the failed operation, not a direct
  re-query of resource state. Need a fixture whose forced-failure step writes a side
  effect that wouldn't block a plain retry, and see whether VQA still reports the
  fixture Pass. Flagged by an adversarial pass but not yet demonstrated either way.

### Bigger / still just an idea
- A model-graded "is this answer actually good" layer, kept clearly separate from the
  deterministic core (so it never becomes a silent dependency of the rest of the engine) —
  the DeepEval-style layer this project has deliberately stayed out of so far.
- A shared dashboard across multiple runs/projects, instead of one Excel file per run —
  likely by adopting an existing open-source result aggregator rather than building one,
  the same "don't build what already exists" approach `--junit-xml` just took for CI.

## Frequently useful context

**Why Excel, not a dashboard website or Markdown?** Business stakeholders filter, sort,
and paste rows into their own trackers. A generated Markdown report doesn't survive that
kind of handling; a workbook does.

**Why is `qa draft` the only AI feature, and why does it only author, never judge?**
Because the moment AI output quietly becomes part of what decides *pass or fail*, the
whole "same input, same output, every time" guarantee the rest of this product is built
on breaks. Authoring a first draft that a human reviews once, then runs deterministically
forever after, doesn't have that problem.

**Plain-language glossary**, for anyone reading this who isn't deep in QA jargon:
- **Deterministic** — the same input always produces the same output. No randomness, no
  "it depends which run."
- **OpenAPI spec** — a structured document (usually JSON or YAML) describing every
  endpoint an API has: what it expects, what it returns, what can go wrong. VQA reads
  this to generate tests automatically.
- **Flaky test** — a test that sometimes passes and sometimes fails on the exact same
  code, usually because of randomness or timing — the single biggest reason teams stop
  trusting their test suite.
- **Accessibility (a11y) check** — verifying a page is usable by someone using a screen
  reader, keyboard-only navigation, or who has low vision (e.g., checking text has enough
  colour contrast to read).
- **Idempotency** — doing the same action twice should either have the same result as
  doing it once, or fail in a clearly understood way (not create two of something by
  accident).

## Links & further reading

- [`QA_ENGINEER_GUIDE.md`](QA_ENGINEER_GUIDE.md) — the full, plain-English walkthrough for
  someone actually using the tool day to day. Start here if you want to *use* VQA.
- [`QA_DRAFT_DESIGN.md`](QA_DRAFT_DESIGN.md) — the design and usage doc for the `qa draft`
  AI-authoring feature, including what it was built on and why it's shaped the way it is.
- [`SCHEMATHESIS_INTEGRATION.md`](SCHEMATHESIS_INTEGRATION.md) — what was reviewed from
  Schemathesis, what VQA already covered, and what G13 (auth enforcement) and a
  classification refinement closed.
- [`KEPLOY_INTEGRATION.md`](KEPLOY_INTEGRATION.md) — what was reviewed from Keploy, why its
  eBPF capture wasn't adopted directly, and how `qa import-har` closes the record-and-
  replay gap deterministically instead.
- [`RECON_MODE_DESIGN.md`](RECON_MODE_DESIGN.md) — the design and usage doc for `qa recon`,
  including the non-negotiable safety rules (link-following only, never a click or a
  submit) and how it feeds into `qa draft`.
- [Root `README.md`](../../README.md) — the top-level repo overview and what's inside each
  folder.
- [`widget-qa-demo/`](../../widget-qa-demo) and [`chat-qa-demo/`](../../chat-qa-demo) — the
  two ready-to-run example projects referenced throughout this document.
- [QAForge](https://github.com/mdrasul/qaforge) — the external multi-agent QA tool
  reviewed for comparison; see the table above for the honest take.
- [Schemathesis](https://github.com/schemathesis/schemathesis) — the property-based
  OpenAPI/GraphQL fuzzer whose built-in checks list informed G13; see
  `SCHEMATHESIS_INTEGRATION.md` above for the honest take on what was and wasn't ported.
- [Keploy](https://github.com/keploy/keploy) — the eBPF-based record-and-replay API testing
  tool whose core idea (not its capture mechanism) informed `qa import-har`; see
  `KEPLOY_INTEGRATION.md` above for the honest take.

---

*Keeping this current: when a roadmap item ships, move it into "What it is today" and
remove it from the roadmap in the same commit as the feature. When status numbers (test
count, commit) go stale, update the header line. This file should never describe a
feature that doesn't exist yet as if it already does.*
