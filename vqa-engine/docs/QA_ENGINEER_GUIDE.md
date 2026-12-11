# The API QA Engine — A Guide for QA Engineers

**Who this is for:** you're a QA engineer, not necessarily a programmer, and
someone has handed you this tool and said "go run it." This document gets you
from zero to a finished test report, explains every unfamiliar word along the
way, and answers the questions you're likely to have.

No prior Python experience is assumed. Wherever a technical word shows up for
the first time, it's explained right there — you don't need to read a glossary
first.

---

## 1. What is this thing, in plain words?

Most APIs get tested by a QA engineer who reads the API's documentation,
writes a request by hand for every case they can think of (does it work with
good data? what if a field is missing? what if a number is too big?), sends
it, and checks the answer. That's slow, and it's easy to accidentally test
the wrong thing or forget a case.

This engine automates the repetitive 80% of that work:

- It reads the API's own technical description (called the **spec** — more on
  that below) and, from that alone, works out a big list of sensible test
  cases: "call this successfully," "send a number that's too big," "leave out
  a field that's required," "send the wrong TYPE of value," "send a value
  that isn't one of the allowed choices," "call this twice and check the
  second call correctly conflicts," "can tenant A see tenant B's data,"
  "does a failure partway through a multi-step action leave anything stuck,"
  "what happens if the body isn't even valid JSON," "does this page load
  cleanly in a real browser, and can a keyboard user use it,"
  and so on.
- It also runs any **extra business scenarios you personally know about**
  that the spec doesn't spell out — like "does the API reject a request with
  no login key?" You write these by hand, once, in a simple text file.
- It sends every one of those requests for real, checks the answers, cleans
  up after itself, and writes everything into an Excel file you already know
  how to read: one row per test, a Pass/Fail/Blocked column, and a summary
  dashboard at the top.

You are still the one deciding *what* matters to test (through the files you
write) — the engine just does the typing, the sending, the checking, and the
reporting for you, the same way every time.

---

## 2. Words you'll see, explained simply

Skip this section if you just want to get going — come back to it whenever a
word trips you up.

| Word | What it means here |
| --- | --- |
| **API** | "Application Programming Interface" — the thing this engine tests. Think of it as a service you talk to over the internet by sending it a request and getting an answer back, the same way a website works, except the answer is data (like a receipt), not a web page. |
| **Endpoint** | One specific "address" of an API you can call, e.g. "create a widget" or "get a widget's details." Each endpoint usually does one job. |
| **Spec / OpenAPI spec** | A file (always named something like `openapi.json`) that describes an API completely: every endpoint, what you must send it, what it sends back, and what can go wrong. It's the API's own instruction manual, written in a format both humans and this engine can read. You don't write this — a developer provides it. |
| **JSON** | A simple, very common way of writing structured data as text, using `{ }` and `[ ]`. You'll see it in the reports and the spec. You don't need to write it by hand. |
| **YAML** | Another way of writing structured data as text, but plainer and easier for a person to type — this is the format you'll use for the config files described later (`qa.yaml`, `resources.yaml`, the files in `cases/`). |
| **Terminal / command line** | The plain black-and-white text window where you type commands instead of clicking buttons. Every instruction in this guide tells you exactly what to type. |
| **Environment (in `qa.yaml`)** | Which "copy" of the API you're pointing at — e.g. `local` (running on your own machine), `qa` (a shared test server), `staging`. Same tests, different address. |
| **Baseline** | The ONE example of "a perfectly good, valid request" the engine builds for each endpoint, using real values it finds (from your own data files, from the spec's examples, or sensible made-up values as a last resort). Every generated test is this baseline, with exactly one thing changed. |
| **Fixture** | A little bit of test data the engine has to create *before* it can run a real test — e.g. to test "get a widget's details," it first needs a widget to exist. The engine creates it, uses it, and deletes it again, every time. You never have to make this data yourself. |
| **Boundary test** | A test that checks the edges of a rule. If quantity must be between 1 and 100, the engine automatically tries 0, 1, 100, and 101, to make sure the limits are actually enforced. |
| **Contract check** | The engine doesn't just check the status code (like 200 or 404) — it also checks that the *shape* of the data coming back matches exactly what the spec promised. This catches subtle bugs like a field being the wrong type or missing entirely, which a quick eyeball check would miss. |
| **Latency** | How long a request took to get a response, in milliseconds. Recorded on every test; only causes a Fail if you've set a speed limit for that endpoint. |
| **Declared case** | A test case *you* wrote by hand (in a `cases/*.yaml` file) because you know something about the business rules that isn't obvious from the spec alone — e.g. "you can't activate something that's already active." |
| **Workflow** | A declared case made of several steps in a row, where a value from an earlier step (like a new ID) is reused in a later one. |
| **Plan** | The full list of tests the engine has worked out it's going to run, before it runs any of them. Saved as `plan.json`. |
| **Results** | What actually happened when the plan was run: pass/fail per test, timing, the exact data sent and received. Saved as `results.json`. You won't normally need to open this file yourself — the Excel report is the human-readable version of it. |
| **Redacted / redaction** | Secrets (API keys, passwords, tokens) are automatically blanked out to `***REDACTED***` everywhere the engine writes anything to disk or to the report, so they never leak into a file you might share. |
| **Run folder** | A new, timestamped folder created every time you do a full run, holding that run's plan, results, and Excel report, so old runs are never overwritten. |

---

## 3. What's on disk

You've been given two folders:

```
vqa-engine/            <- the engine itself (the "program"). You won't edit this.
widget-qa-demo/        <- a ready-made example PROJECT you can run right now.
```

A **project** folder (like `widget-qa-demo/`) is what belongs to one API you
want to test. It holds:

```
widget-qa-demo/
├── openapi.json        <- the API's spec (a developer gives you this)
├── qa.yaml              <- which environment(s) to test, a couple of settings
├── resources.yaml       <- how to create/clean up the engine's own test data
├── data/
│   └── common.yaml      <- known-good values you want the engine to use
├── cases/
│   └── auth.yaml         <- business scenarios YOU wrote by hand
└── runs/                 <- created automatically; one folder per test run
```

`widget-qa-demo/` is a demo, built against a small practice API — not a real
project. It exists purely so you can see every step working before you set up
a real one. Everything below walks you through running it.

---

## 4. One-time setup

You only need to do this once per machine.

> **Windows users, read this first.** If typing `python` gives you a message
> like *"Python was not found; run without arguments to install from the
> Microsoft Store..."*, that's Windows intercepting the command with its own
> stub, even though Python is actually installed. Use **`py`** instead of
> **`python`** for the one setup command below that needs it (Step 2) — `py`
> is a separate, official Python launcher that isn't affected by this. See
> [Troubleshooting](#8-troubleshooting) if you'd rather fix it permanently.

1. **Open a terminal** inside the `vqa-engine` folder (not the folder above
   it — make sure you `cd` into `vqa-engine` first).
2. **Create a private Python workspace** (called a "virtual environment" — it
   just keeps this tool's software separate from anything else on your
   machine, so nothing conflicts):

   ```bash
   py -m venv .venv
   ```

3. **Turn it on:**

   - Windows: `.venv\Scripts\activate`
   - macOS/Linux: `source .venv/bin/activate`

   You'll know it worked because your terminal prompt now starts with
   `(.venv)`. You need to do this activation step every time you open a new
   terminal window to use the engine (not just once ever). Once it's
   activated, plain `python` works correctly for everything else in this
   guide — the Store-alias problem only ever affects the *first* command,
   before a virtual environment exists.

4. **Install the engine and its dependencies** (this downloads everything it
   needs — you need an internet connection for this one step only):

   ```bash
   pip install -e .
   ```

5. Optional, but you'll want it for the demo below — install the tools needed
   to run the practice API:

   ```bash
   pip install -e ".[test]"
   ```

That's it. From here on, every command below assumes you're inside
`vqa-engine`, in a terminal where you've activated `.venv`.

---

## 5. Running the demo, step by step

The demo needs two terminal windows open at once: one running a small
practice API to test against, and one where you type the QA commands.

### Step 1 — Start the practice API (Terminal 1)

Make sure you're inside `vqa-engine` with `.venv` activated (Step 3 of
[section 4](#4-one-time-setup) — your prompt should start with `(.venv)`; a
brand-new terminal window always needs that repeated), then:

```bash
python scripts/run_demo_server.py
```

You'll see:

```
Demo Widget API starting at http://127.0.0.1:8000
API key for this demo: test-secret-value
Press Ctrl+C to stop.
```

**Leave this window open and running.** This is standing in for "the real
API" — in a real project, this would already be running somewhere (locally,
or on a shared QA server) and someone else would have started it. Don't type
anything else into this window; just watch it if you're curious, or minimize
it.

### Step 2 — Tell the engine the API key (Terminal 2)

Open a **second** terminal, activate `.venv` in it too (step 4.3 above), then
go to the demo project folder:

```bash
cd ../widget-qa-demo
```

The demo API requires a login key on every call. `qa.yaml` never holds a
secret directly — it references one by name (`${secret:WIDGET_API_KEY}`),
and you supply the actual value one of two ways:

**Option A — a local secrets file (recommended: set it once, forget it).**
Create a file called `.secrets.yaml` right inside the project folder
(`widget-qa-demo/.secrets.yaml`) with:

```yaml
WIDGET_API_KEY: test-secret-value
```

That's it — every command from here on picks it up automatically, in every
terminal window, forever (until you change it). **This file holds a real
credential in plain text — never commit it.** The demo project's
`.gitignore` already excludes it; if you set up your own project later,
make sure yours does too (`qa lint` will warn you if it doesn't).

**Option B — an environment variable**, if you'd rather not have it on disk
at all, or you're temporarily overriding what's in `.secrets.yaml`:

- Windows (PowerShell): `$env:WIDGET_API_KEY = "test-secret-value"`
- Windows (cmd.exe): `set WIDGET_API_KEY=test-secret-value`
- macOS/Linux: `export WIDGET_API_KEY=test-secret-value`

An environment variable always wins over `.secrets.yaml` if you somehow have
both — but you need to set it again every time you open a new terminal
window, which is exactly the friction Option A avoids. In a real project,
ask whoever manages the API for the real key either way.

### Step 3 — Check your config is valid: `qa lint`

```bash
qa lint .
```

This is the safe, "did I set things up correctly" check — **it never sends a
single request to the API.** It just reads your spec and your `.yaml` files
and tells you if anything's wrong.

Expected output:

```
OK: 6 operations, 2 cases declared
```

If something's wrong instead, you'll get a list of every problem found, each
naming the exact file and field — see the [Troubleshooting](#8-troubleshooting)
section below for common ones.

### Step 4 — See the test list without running it: `qa plan`

```bash
qa plan .
```

This works out the full list of tests — but still doesn't call the API yet.
It's useful for previewing "what's about to happen" and for a developer or
lead to review before a big test run.

Expected output:

```
58 tests planned: 6 happy, 8 boundary, 9 required-missing, 25 invalid-value, 4 malformed-body, 6 declared-case, 0 blocked
plan written to plan.json
```

A `plan.json` file appears in the folder. You generally won't need to open
it — `qa run` (next) does everything `qa plan` does and then actually
executes it.

**Noticing when the test list itself changes.** The spec can change under
you — a developer adds a field, tightens a constraint, adds an endpoint.
`qa plan` always tells you whether today's test list differs from the one
you last accepted:

```bash
qa plan .              # first time: "no plan.lock.json yet -- run `qa plan --lock`..."
qa plan . --lock        # accept the current plan as the baseline (commit plan.lock.json)
qa plan .               # later: "plan matches the locked baseline (53 tests)"
                        #    or: "plan differs from the locked baseline: 2 added, 1 changed (50 unchanged)"
```

This is informational, never a hard failure — unlike the Coverage Gate, a
changed plan isn't necessarily wrong, it's just something worth a human
glance before the next `qa run`. `qa run` prints a one-line reminder too if
the plan has drifted since the last `--lock`. Commit `plan.lock.json` to
git like any other project file, and run `qa plan --lock` again whenever
you've reviewed a change and want to accept it as the new baseline.

### Step 5 — Actually run the tests: `qa run`

```bash
qa run .
```

This is the one you'll use day to day. It plans, executes every test for
real against the running API, cleans up anything it created, and builds the
Excel report — all in one go.

Expected output (a small number of these are *supposed* to fail in the demo
— see [FAQ #1](#9-frequently-asked-questions) for exactly why):

```
Fail: 5, Pass: 24 -- report: C:\...\widget-qa-demo\runs\2026-09-22_0927_YOGAMAHA_local\widget-qa-demo_QA_Report.xlsx
```

### Step 6 — Open the report

Open the `.xlsx` file the last line points you to (inside the new folder
under `runs/`) in Excel. That's it — you're done with your first run.

Want to run it again? Just repeat Step 5. Every run gets its own new folder
under `runs/`, so nothing is ever overwritten.

**Only want to run some tests?** Add `-k` followed by a word to match against
test names, e.g. `qa run . -k happy` runs only the "happy path" tests, or
`qa run . -k createWidget` runs only tests for that one endpoint.

**Want it faster?** Add `--workers N` to run N tests at once instead of one
at a time, e.g. `qa run . --workers 4`. Against a real network-bound API this
is a real win — one pilot run of 70 tests went from 65s to 22s with
`--workers 6`. It's opt-in, not the default, for one specific reason worth
understanding before you turn it on:

> **Parallel runs can produce DIFFERENT, WORSE results than a sequential run
> if your test data reuses the same identifier across tests.** Example hit
> during real testing: a project's `data/common.yaml` had
> `asset_id: qa-asset-${run_id}` — the same value for every test in one run,
> by design, since sequentially each test fully finishes (including cleanup)
> before the next one starts. Under `--workers`, several tests now create a
> resource with that *same* asset_id at the *same* time, and the real API
> correctly rejected the second one as a conflict — a false Fail that has
> nothing to do with a real bug, just two tests colliding with each other.
>
> This isn't a flaw in `--workers` itself (a fake-server test confirms it
> produces byte-identical results to a sequential run when tests don't share
> an identifier) — it's a property of that project's test data. If you turn
> `--workers` on and see failures that don't reproduce sequentially, look for
> `${run_id}`-only identifiers shared across multiple cases/fixtures first,
> before assuming the API regressed.

---

## 6. Reading the Excel report

### The Dashboard sheet

Opens first. Everything on it is a **plain number written at report-generation
time** — not a live spreadsheet formula — so it reads correctly even in a tool
that isn't Excel, or if nobody ever opens it to let formulas recalculate.

- **Test execution summary** — Total / Passed / Failed / Blocked / Not
  Executed and Pass %.
- **Failures by root cause** — every Fail is bucketed into
  `auth/credential` (your own token/API key is the problem), `environment/config`
  (the service itself is broken, not your request), or `application defect`
  (a real bug — see Bug Tracking). This is a heuristic based on HTTP status
  (401/403 → auth, 5xx → environment); if it gets one wrong for your API,
  override it in `qa.yaml`'s `failure_categories` (see §7).
- **Blocked, grouped by root cause** — if ten tests are all Blocked by the
  same underlying setup gap, this is one line, not ten.
- **Top issues** — which operations have the most application-defect
  failures, worst first.
- **Out of scope / not executed this run** — which tests didn't run.

### The Bug Tracking and Commitments Coverage sheets

Two more sheets are filled in automatically (only when you're using the
engine's default report — a custom template you supply yourself is never
touched):

- **Bug Tracking** — one row per Fail classified as an `application defect`
  (see above), with a Bug ID, repro steps, expected vs. actual, and a
  Severity/Priority the engine assigns by default (anything that looks
  auth/security-related is escalated to P1/Critical). `auth/credential` and
  `environment/config` failures are counted on the Dashboard but don't get a
  bug row — they're not application bugs.
- **Commitments Coverage** — "did the thing we promised actually work,"
  one row per business commitment, not per test. Empty until you write a
  `commitments.yaml` (see §7) — until then it just says so.

### The Test Cases sheet — one row per test (mostly)

Every cell wraps and the row height adjusts to fit its content, so you
shouldn't need to resize anything by hand to read a row — click a cell to
see it in the formula bar if a very long one still feels cramped.

| Column | What it is |
| --- | --- |
| Test Case ID | A short, stable name for the test, e.g. `createWidget.happy` or `case.auth.missing_api_key_is_rejected.getWidget`. Stable means: if you run this again next week, the same test keeps the same ID, so you can compare runs over time. |
| Module | Which part of the API this belongs to, from the spec's own grouping. |
| Test Scenario | A one-sentence description of what's being checked, e.g. "Boundary: body.quantity just below the minimum is rejected (expects HTTP 422)". |
| Test Case Description | The technical detail behind that sentence — which rule generated it, the exact field/edge, or (for a hand-written case) which operations it chains together. |
| Test Data | The exact request that was sent — method, path, and any non-empty path params/query/headers/body, pretty-printed and secrets already blanked out. Empty sections (e.g. no query params) are left out rather than shown as clutter. |
| Expected Result | What the engine expected back. |
| Actual Result | What actually came back: the HTTP status, how long it took, and the response body, pretty-printed. If it failed, the specific reason is appended at the bottom. |
| Status | **Pass**, **Fail**, **Blocked**, or **Not Executed** — see below. |
| Endpoint | Which API address was called. |
| Basis | Only filled in for hand-written cases (see [Declared cases](#declared-cases) below) — where the expected behavior came from: a spec description, a conversation with a developer, or a flagged **guess**. |

### The four statuses

- **Pass** — worked exactly as expected.
- **Fail** — something was wrong: wrong status code, wrong data shape, wrong
  value, or too slow (if a speed limit is set). The Actual Result and error
  message tell you what specifically didn't match.
- **Blocked** — the test never got to run at all, because the engine
  couldn't work out a piece of data it needed (most commonly: a config file
  is missing a "how do I create one of these first" instruction). This is
  **not the API's fault** — it's a setup gap on the QA side. The reason is
  spelled out in the Actual Result column.
- **Not Executed** — skipped on purpose, usually because you used `-k` to
  only run some tests.

### A note on row counts

Sometimes there are more than ten very similar checks for the same endpoint
(e.g. "each required field, removed one at a time"). If **all of them
passed**, the report collapses them into one summary row to keep things
readable — you'll still find every individual result on the separate
**Generated Checks** sheet. The moment even one of those checks fails or is
blocked, nothing is collapsed — every row is shown individually in Test
Cases, so a real problem can never hide inside a summarized count.

### Declared cases

Rows whose Test Case ID starts with `case.` come from the files you (or a
teammate) wrote by hand in the `cases/` folder — business rules the spec
alone doesn't state. Their **Basis** column tells you how confident that
expectation is:

- a spec description, or a specific date you confirmed it with a developer —
  trustworthy.
- **"guess -- confirm with dev"** — someone's best guess at expected
  behavior, not yet confirmed. Treat a Fail on one of these as "go ask," not
  "the API is broken."

---

## 7. Setting up your own project (not the demo)

Once you're comfortable with the demo, setting up a real project means
creating a new folder shaped like `widget-qa-demo/` — full details for each
file are outside this guide's scope, but in short:

1. Ask the developer for the API's `openapi.json` and put it in your project
   folder.
2. **Explore it with `qa describe` before writing anything else** (see
   below) — this tells you exactly what each operation needs, without
   having to read the raw spec file yourself.
3. Copy `qa.yaml` from the demo, change the `spec` path, the `url`, and the
   API key header/name to match the real API.
4. Fill in `resources.yaml` for anything the API needs "pre-made" before it
   can be tested (ask a developer if you're unsure how to create one of a
   given thing and clean it up again).
5. Add anything in `data/common.yaml` you know is a valid, safe value to use
   (e.g. a real app ID everyone's allowed to use for testing) — `qa
   describe` shows you exactly which fields need this.
6. Write your own business scenarios under `cases/`, following the shape in
   `widget-qa-demo/cases/auth.yaml`.
7. Run `qa lint` until it says OK, then `qa plan`, then `qa run`.

If you get stuck writing one of these files, ask whoever set up the engine
for you — the file formats are locked down and documented in the project's
build document, but they take some getting used to on a first try.

### A few more qa.yaml options worth knowing about

- **`coverage_exceptions`** — a list of operationIds. By default, `qa
  plan`/`qa run` **refuse to run at all** if any operation in the spec has
  zero tests covering it — this is on purpose, so a gap in coverage can
  never quietly ship as a report with a missing row. If an operation is
  genuinely out of scope (e.g. deprecated), list its operationId here to
  opt it out; anything else, add a test instead.
- **`error_envelope_schema`** — an inline JSON Schema. If your API promises
  every error response includes certain fields (e.g. `retry_after`), put
  that shape here once and every 4xx/5xx response the engine ever captures
  gets checked against it — catches a field an individual endpoint's own
  spec entry forgot to require.
- **`failure_categories`** — overrides for the Dashboard's root-cause
  buckets (see §6), keyed by HTTP status or by a `error_code` field in the
  response body, e.g.:
  ```yaml
  failure_categories:
    status:
      "500": "application defect"   # this API's 500s are always real bugs
    error_code:
      DYNAMODB_TABLE_MISSING: "environment/config"
  ```
- **`idempotency_conflict_status`** — a status code, e.g. `409`. When set,
  every mutating operation (POST/PATCH/PUT/DELETE) with a single declared
  2xx automatically gets a second, auto-generated test: call it, then call
  the EXACT SAME request again, expecting this status the second time.
  Left unset (the default), no idempotency tests are generated at all —
  never guessed. Override it for one specific resource in `resources.yaml`
  (`resources.<name>.idempotency_conflict_status`) if that resource's
  double-create conflict differs from your project's general default. If
  you've already hand-written a declared case ending in "call it, then
  call it again" for an operation, this rule steps aside for that
  operation automatically — you won't get a duplicate row.
- **`resources.<name>.tenant_scoped` + `.read`** — opts a resource into
  cross-tenant isolation testing: the engine creates it as your primary
  tenant, then attempts to read it as a second tenant (configured via each
  environment's `secondary_tenant_headers`), and checks the response is
  indistinguishable from "doesn't exist." Needs `read: {operation, path}`
  (same shape as `cleanup`) so the engine knows how to read the resource
  back. Leave `tenant_scoped` unset (the default) for a single-tenant
  project or a resource nothing else can see anyway — nothing extra is
  required.
- **`resources.yaml`'s `transactional_integrity`** — forces one step of a
  named fixture to fail on purpose, then checks the fixture doesn't leave a
  stuck or orphaned resource behind. This is the one that would catch a bug
  like "an onboarding call that fails halfway through leaves an
  unrecoverable half-created record" mechanically, instead of needing a
  human to notice it. Example:
  ```yaml
  fixtures:
    active_widget: [createWidget, { operation: patchWidget, body: { action: activate } }]

  transactional_integrity:
    active_widget:
      after_step: 0          # steps up through index 0 (createWidget) run normally
      override: { body: { action: not_a_real_action } }   # step 1 (patchWidget) is forced to fail
      acceptable_conflict_status: 409   # optional -- a documented, non-stuck outcome besides a clean retry
  ```
  The forced failure is checked at RUN time, not guessed at config time: if
  your override doesn't actually get rejected, that's itself reported as a
  Fail ("the failure injected... unexpectedly SUCCEEDED"), so a typo here
  can't silently turn into a no-op test. After the forced failure, the
  engine retries the same step normally and expects either a clean success
  or `acceptable_conflict_status` — anything else (a different error, a
  timeout, a permanently stuck resource) is a Fail worth investigating.
  Only supports a fixture whose steps act on the ONE resource it itself
  creates (the common lifecycle-fixture shape, e.g. `active_widget` above)
  — a fixture needing a genuinely separate, independently-built fixture
  isn't supported and is reported clearly if attempted.

### `qa describe`'s examples get replayed automatically (G10)

If the spec attaches a documented `example` to both a request and its
paired 2xx response, the engine replays it verbatim — no configuration
needed. A mismatch means either the docs or the implementation is wrong;
the report doesn't guess which. An operation whose example is missing a
required field shows up as **Blocked**, naming the missing field, rather
than silently filling it in with other data.

### Testing a web page in a real browser (UI checks)

Everything above tests an API (the hidden service behind a screen). VQA can
also open a **web page in a real, invisible browser** and check it. There are
two kinds of UI check.

**1. Four free checks per page — nothing for you to write.** List the pages
in `qa.yaml` and each one gets:

| Check | Plain-English question |
|---|---|
| Loads | Does the page itself come back without an error? |
| Console is clean | Does it log any JavaScript errors while loading? (Open a browser's developer tools and look at "Console" — those red lines.) |
| No failed requests | Does anything the page asks for — an image, a script, a call to the API — fail or come back as an error? |
| Accessible | Would a screen reader or keyboard user be blocked? (Missing image descriptions, unreadable colour contrast, unlabelled inputs.) Checked with the standard `axe-core` rules. |

```yaml
# qa.yaml -- a UI-only project needs no API spec at all
environments:
  local:
    ui_url: http://127.0.0.1:8002
ui:
  pages: [/, /clean]
  a11y_min_impact: serious    # minor | moderate | serious | critical
  ignore_requests: ['favicon\.ico']   # optional: known-harmless noise (regular expressions)
  navigation_timeout_ms: 15000   # how long opening a page may take (default 15000)
  navigation_retries: 1          # extra tries if opening a page TIMES OUT (default 1; 0 = never retry)
  screenshots: true              # save a picture of every failed UI test (default true)
  a11y_accepted:                 # optional: known, pre-approved accessibility findings (see below)
    - rule: color-contrast
      page: /
      target: footer
      reason: "pre-existing marketing footer issue, JIRA-456"
      expires: 2026-12-31
```

**Screenshots.** When a UI check or case fails, the engine saves a full-page
picture of the screen at that moment to the run's `screenshots/` folder, and the
report's Actual Result cell ends with `Screenshot: screenshots/<test id>.png`
(click that cell in Excel to open the picture; the link is relative, so it keeps
working if you zip or move the whole run folder). For a
case it is the screen exactly as the failing step saw it. With `repeat`, the
first failing run is the one kept. Passing tests save nothing.

**Slow first load.** Opening a page has its own, longer timeout than clicks and
checks, and a page that times out is tried once more — a cold start shouldn't
be reported as a broken page. A retry is never hidden: the result carries a
note such as "`/chat` needed 2 attempts". A refused connection is *not* retried
(it will fail the same way again).

Each check gets a brand-new browser page, so one problem never hides another,
and a failure names exactly what broke ("`GET /static/logo.png -> HTTP 404`").
Accessibility failures list the offending elements, and for colour contrast the
measured ratio against the required one ("`h1 (ratio 1.26, needs 4.5:1)`").

**Accepted findings — a known issue shouldn't fail every run.** Add an entry
under `ui.a11y_accepted` (shape above) to stop a specific, already-known
accessibility finding from failing the check. Matching is narrow on purpose:
`rule` (an axe-core rule id, e.g. `color-contrast`, `image-alt`) is required,
so nothing ever accepts "any issue"; `page` and `target` (a substring match
against the element's selector) narrow it further to one page and/or one
element. An accepted finding is never just hidden — it's still counted and
shown as accepted in the result ("`2 more accepted (pre-approved, see
ui.a11y_accepted)`"), and the check only passes once every *remaining*,
non-accepted violation clears. `expires` (optional, `YYYY-MM-DD`) makes it
fail again past that date, so an accepted issue doesn't quietly outlive
whatever reason it was accepted for.

**Accessibility mid-case — `check_accessibility`.** The four free page checks
run once, at page load. A declared case can also run axe-core at any point in
its own steps — after a modal opens, after a reply streams in, wherever the
step sits — with `- check_accessibility` (optionally `{ min_impact: critical
}` to override `ui.a11y_min_impact` for just that step). It follows the same
accepted-findings rules as the page check, and a failure behaves like any
other step failure: it names the step, takes a screenshot, and stops the case.

```yaml
- name: no new accessibility issues after the reply renders
  page: /clean
  steps:
    - fill: { selector: "#message", value: "What are your hours?" }
    - click: "#send"
    - expect_text: { selector: "#messages .bot", nth: last, contains: "9am-5pm" }
    - check_accessibility
```

**2. Your own cases, in `ui_cases/*.yaml`.** For things only a person knows —
"when I ask about refunds, the answer should say 14 days":

```yaml
- name: refund window matches the knowledge base
  page: /clean
  steps:
    - fill: { selector: "#message", value: "How long is the refund window?" }
    - click: "#send"
    - expect_text: { selector: "#messages .bot", nth: last, contains: "14 days", not_contains: "30 days" }
  source: "knowledge base: refunds within 14 days"
```

| Step | What it does |
|---|---|
| `goto: /path` | open another page |
| `fill: {selector, value}` | type into a field |
| `click: "<selector>"` | click something |
| `dblclick: "<selector>"` | double-click |
| `hover: "<selector>"` | move the mouse over it (reveals hover-only buttons and menus) |
| `check` / `uncheck: "<selector>"` | tick or untick a checkbox or radio button |
| `select_option: {selector, value}` | pick a dropdown entry, by its value or its visible label |
| `press: {selector, key}` | press a key, e.g. `Enter` |
| `wait_for` / `expect_visible` / `expect_hidden: "<selector>"` | wait for, or check, an element |
| `expect_text: {selector, ...}` | check text (conditions below) |
| `expect_count: {selector, count}` | exactly this many matching elements |
| `expect_url: {contains / equals / matches}` | where the browser is now |
| `check_accessibility` (optionally `{min_impact}`) | run axe-core right now, wherever this step sits |

A **selector** is how you point at an element on the page — most often `#id`
or `.class-name`. (In a browser: right-click the element → Inspect.)

`expect_text` checks *properties* of the text, never exact wording, because
what an AI product says legitimately varies from run to run: `contains`,
`not_contains`, `matches` / `not_matches` (a regular expression), `equals`,
and `is_json: true`. Two details that matter:

- **It waits for the answer to finish first.** Many chat screens stream a
  reply word by word. The check waits until the text has appeared *and* stopped
  changing, and only then judges it. Otherwise "must NOT contain the secret"
  would pass instantly, before the reply had said anything.
- **`nth: last`** picks the newest matching element (the latest reply);
  the default is the first.

**Flaky AI answers — `repeat`.** One passing run proves little when an answer
can vary. `repeat: 10` runs the whole case ten times, each on a fresh page; by
default all ten must pass, or set `min_pass: 8` to allow some slack. The
report says exactly how many passed ("passed 5/10 runs (needed 10)"), turning
"it's flaky" into a number.

**Passwords.** Write `${secret:NAME}` in a `fill` value. The engine reads it
from an environment variable or `.secrets.yaml` at the moment it types, and
the plan and report only ever show the `${secret:NAME}` text — never the
password. A missing secret gives **Blocked**, not Fail.

**Signing in once — `ui.login`.** Most existing products sit entirely behind
a login. Without this, every single declared case would have to repeat its
own sign-in steps before doing anything else. Add `ui.login` to `qa.yaml` and
it runs once, the first time any check needs a page — every check and case
after that starts already signed in:

```yaml
ui:
  login:
    steps:
      - goto: /login
      - fill: { selector: "#username", value: "demo" }
      - fill: { selector: "#password", value: "${secret:UI_PASSWORD}" }
      - click: "#login-submit"
      - expect_url: { contains: "/dashboard" }
```

Same step vocabulary as a case, including `${secret:NAME}` for the password —
never written to the plan or the report, same as everywhere else it's used.
What the login produces (the session's cookies) lives only in a temporary
folder for that one run and is deleted when the run ends — it is never
written into your project, a report, or any other file.

If the login itself fails — a selector changed, the password is wrong —
every check and case that needed a page is reported **Blocked**, naming
exactly which login step failed, not a confusing unrelated failure on
whatever it tried to check next. Login is attempted once per `qa run`; if it
fails, it is not retried for every subsequent test.

**`--workers N` shares one login, not one per worker.** Each `--workers`
process gets its own browser, but they all coordinate over a shared,
run-scoped directory so only the first one that needs a session actually
runs the login steps — every other worker reuses that exact same session
(or, if the login fails, that exact same error) instead of running its own.
A real app that only allows one active session per account is never put at
risk by several workers logging in with the same credential at once.

**Checking the logged-out view too — `anonymous`.** `ui.login` applies to
every page and case by default, but sometimes you need to verify a page as a
logged-out visitor sees it *in the same run* as everything else — a public
landing page, or the login page itself redirecting correctly. Mark a
declared case `anonymous: true` and it skips the saved session entirely
(and isn't affected if the login happens to fail elsewhere in the run — it
never needed it):

```yaml
- name: anonymous visitor is redirected to login
  page: /dashboard
  anonymous: true
  steps:
    - expect_url: { contains: "/login" }
```

For the zero-authoring page checks (not a declared case), list the page
under `ui.anonymous_pages` instead — it must also appear in `ui.pages`:

```yaml
ui:
  pages: ["/", "/dashboard"]
  anonymous_pages: ["/dashboard"]
  login:
    steps: [...]
```

**Mobile viewport and other browsers — `ui.devices`.** By default every
check and case runs once, in headless Chromium at a desktop size. Add
`ui.devices` to run EVERY page check and declared case once per listed
device instead — using Playwright's own built-in device list, so a mobile
viewport, user agent, and touch support all come from one well-tested
name, not a config you have to assemble yourself:

```yaml
ui:
  pages: ["/"]
  devices: ["Desktop Chrome", "iPhone 13", "Desktop Firefox"]
```

Each device gets its own device-suffixed test_id (`ui.page.root.loads.iphone_13`),
so a mobile-only regression shows up as its own row, not hidden inside a
passing desktop result. `ui.login` still only runs once, on the default
desktop Chromium profile — the session it saves is a plain cookie jar, and
loading it into a different device's context works the same as loading it
into a fresh Chromium one. A device name Playwright doesn't recognize is
**Blocked**, not a crash, naming the bad name. Leaving `devices` unset
(the default) is identical to how every project worked before this
existed — nothing changes until you opt in.

**Reaching into an iframe — `frame`.** Any step with a `selector` (not
`goto`, `expect_url`, or `check_accessibility`) can add `frame` to reach
inside an iframe instead of the main page, via Playwright's own
`frame_locator` — not a new mechanism:

```yaml
- fill: { frame: "#payment-frame", selector: "#card-number", value: "4242" }
- click: { frame: "#payment-frame", selector: "#pay-submit" }
- expect_text: { frame: "#payment-frame", selector: "#pay-result", equals: "Paid" }
```

A step with no `frame` targets the main page exactly as before — this is
opt-in per step, not a project-wide setting.

**Recording a video or trace of a failure — `ui.video` / `ui.trace`.**
Screenshots are on by default; a video (Playwright's own recorder) or a
full Playwright trace (opens in Playwright's own trace viewer — timeline,
DOM snapshots, network) are opt-in, since both are heavier than a PNG:

```yaml
ui:
  video: true
  trace: true
```

Same discipline as the screenshot: only a **failing** check/case's
recording is kept (written to the run's `videos/`/`traces/` folder and
linked from the report); a passing one is discarded immediately, never
written. With `repeat`, only the first failing run's is kept.

**Tuning how long a streamed answer is given to finish — `ui.settle_ms`.**
`expect_text` waits for the element's text to stop changing for this long
before checking it — otherwise "must not contain X" could pass on a
streaming AI reply that simply hadn't typed X yet. The 300ms default fits
the demo app in this repo; a slower real production LLM response may need
more:

```yaml
ui:
  settle_ms: 800
```

**Try it** (Command Prompt, two windows). From `vqa-engine`, with the
virtual environment active:

```bash
python scripts/run_demo_chat.py          :: window 1 -- leave running
```

```bash
cd ..\chat-qa-demo                         :: window 2
qa lint .
qa run .
```

`chat-qa-demo` is a deliberately flawed little support chatbot: expect its
`/` page to fail three of the four free checks and the bot to fail five of
the nine declared cases, each one a mistake planted on purpose.

**Limits worth knowing:** UI cases are **written by a person** — unlike the
API checks there is no spec to generate them from. They use selectors, so a
redesign that renames an element breaks the case (that is a real cost of any
browser testing). Chromium is the default; `ui.devices` (above) is how you
add mobile viewports or other engines. Nothing here judges *meaning* — it
can check that a reply contains "14 days", not whether the reply is helpful.

### commitments.yaml (optional) — "did we deliver what we promised"

A separate, optional file at your project's root. One entry per business
commitment, linked to the Test Case IDs that verify it:

```yaml
commitments:
  - id: C1
    text: "A revoked code can never be re-activated"
    test_ids: [case.codes.activate_a_revoked_code_is_rejected]
```

Feeds the report's **Commitments Coverage** sheet: Pass if every linked test
passed, Fail if any failed, Partial for a mix, "Not tested" if none of the
IDs matched an actual test. No commitments.yaml, no problem — the sheet just
says none were declared.

### Exploring a spec with `qa describe`

You don't need to open the raw `openapi.json` file yourself, or ask someone
to read it for you. `qa describe` shows the same information in plain text:

```bash
qa describe .
```

lists every operation in the spec:

```
6 operations in this spec:

  healthCheck    GET    /health
  createWidget   POST   /widgets
  getWidget      GET    /widgets/{widget_id}
  ...
```

Then dig into one:

```bash
qa describe . createWidget
```

shows its parameters, every required and optional field (nested fields
too), value constraints (min/max, length limits, allowed values), spec
examples, and every possible response shape — including the actual error
codes it can return. This is exactly the information you need to fill in
`resources.yaml`, `data/common.yaml`, and to write accurate `cases/*.yaml`
files, without anyone having to hand-inspect the spec's JSON for you.

You can also point it straight at a spec file before you've even created a
project folder yet: `qa describe path/to/openapi.json`.

### Running in CI

`qa run`'s own exit code is 0 only if every test Passed, so wiring it into
any CI system is just "run this command, let it fail the build" — no VQA-specific
integration needed. For a CI system that shows individual test results
natively (GitHub Actions, GitLab, Jenkins, …), add `--junit-xml`:

```bash
qa run . --junit-xml junit.xml
```

That's pytest's own `--junitxml` under the hood, not a format VQA invents,
so it works with any CI result viewer that already understands JUnit XML.
[`.github/workflows/qa-demo.yml`](../../.github/workflows/qa-demo.yml) at
the repo root is a complete, working example against `widget-qa-demo`:
install the engine and Playwright's browsers, start the target app, run
`qa run`, publish the JUnit results, and upload the Excel report and
`plan.json` as build artifacts. No custom scheduler and no dashboard here
— GitHub Actions (or whatever CI you already run) is the scheduler, and the
uploaded report is already something a person can open.

---

## 8. Troubleshooting

**Typing `python` says "Python was not found; run without arguments to
install from the Microsoft Store..." even though Python is installed**
This is a Windows quirk, not a real missing installation: Windows ships a
placeholder `python.exe` that intercepts the command before your real Python
is found, unless a virtual environment is already active. Two options:

- Easiest: use `py` instead of `python` for any command you need to run
  *before* your virtual environment is created/activated (see Step 2 in
  [section 4](#4-one-time-setup)). Once `.venv` is activated, plain `python`
  works fine for everything else.
- Permanent fix: Windows Settings → Apps → Advanced app settings → App
  execution aliases → turn **off** the two "App Installer python.exe /
  python3.exe" switches.

**`qa lint` says "file not found"**
`qa.yaml` (or the file it points to as `spec`) isn't where the engine
expects. Check you're running the command from inside the project folder,
and that the `spec:` line in `qa.yaml` points to the right file.

**`qa lint` complains about a `${secret:...}` value**
You haven't set the environment variable it's asking for in your current
terminal window (see Step 2 above). This resets every time you close the
terminal.

**`qa run` says nothing happened / "no tests planned"**
Your `-k` filter didn't match anything. Try `qa run .` with no `-k` at all.

**A test is Blocked, not Failed**
Something the test needed didn't have a "how to create one" instruction in
`resources.yaml`. Read the reason in the Actual Result column — it names the
exact missing piece.

**The practice API window says "Address already in use"**
Something is already using port 8000 on your machine (maybe an old copy of
the demo server is still running). Close that first, or stop whatever else
is using it.

**Everything is failing at once**
Almost always means the practice/real API isn't actually running, or the
`url:` in `qa.yaml` doesn't match where it's actually listening. Check
Terminal 1.

---

## 9. Frequently Asked Questions

**Q1: In the demo, 5 tests fail. Is the tool broken?**

No — that's a genuine, correct finding, not a bug. Those 5 are the
"missing API key is rejected" case, marked `Basis: guess -- confirm with
dev`. The practice API really does reject those calls with a 401 (unauthorized) status, exactly as the case
expects — but the API's own spec never actually *declares* that 401 is a
possible answer for those endpoints. The engine checks BOTH things (did I
get the right status? AND does the response match what the spec promises?),
and a mismatch on the second one is reported as a Fail, with the exact
reason ("Unknown response http status: 401") in the Actual Result column.
This is precisely the sort of spec/reality gap this tool exists to surface —
in a real project, this is exactly what you'd take back to a developer:
"should 401 be added to the spec here?"

**Q2: Do I need to know how to code?**

No. Running the engine only needs the terminal commands in this guide.
Writing your own `cases/*.yaml` files uses plain YAML, not code — closer to
filling in a structured form than programming.

**Q3: Can the engine accidentally break or mess up real data?**

No — by design, it only ever creates and deletes resources it created itself
during that same run (tracked by the exact ID the API handed back when it
was created). It never modifies or deletes anything that already existed
before the run started.

**Q4: Will running this twice give different results?**

The same config and the same spec always produce the exact same **plan**
(the same tests, in the same order) — that's guaranteed. The **results**
depend on the real API's actual behavior at the time, so if something on the
API's side changes between runs, results can too. That's expected — it's not
a randomness problem, it's the API answering differently.

**Q5: What do I do with secrets like API keys — can I just put them in
`qa.yaml`?**

No — write `${secret:SOME_NAME}` in the file instead, and set `SOME_NAME` as
an environment variable in your terminal, the way Step 2 showed. The engine
also automatically blanks out anything named like a token, password, or API
key wherever it writes a file, as a second layer of protection.

**Q6: The report has fewer rows than "N tests planned" said. Where did they
go?**

Almost certainly the row-collapsing described in [section 6](#a-note-on-row-counts)
— a large all-passing group became one summary row, with the details moved
to the Generated Checks sheet. Check there before assuming anything's
missing.

**Q7: Can I edit the Excel report by hand?**

You can, but don't rely on it: the Dashboard's counts are formulas reading
from the Test Cases sheet, so hand-edits will shift those numbers. If you
need to track your own investigation notes, use the (empty, human-owned) Bug
Tracking sheet — the engine never writes to it or reads it back.

**Q8: What's the difference between `qa plan` and `qa run`?**

`qa plan` only works out and previews the test list — it never talks to the
API. `qa run` does everything `qa plan` does, and then actually executes
every test and produces the report. Use `qa plan` when you just want to
sanity-check what's about to happen; use `qa run` to actually test.

**Q9: I ran it and got a totally different, much longer error message full
of code. What do I do?**

That's most likely an "EngineError" — a bug in the tool itself, not a
finding about the API under test. Note the exact test ID and copy the full
error message to whoever maintains this engine.

---

## 10. What this tool does not do (yet)

- It doesn't invent business rules for you — it only runs the ones you write
  down in `cases/`. There's one optional exception: `qa draft` (needs
  `pip install "vqa-engine[draft]"` and an Anthropic API key) can turn a
  ticket plus any attached files — a PRD, a screenshot, a sample response —
  into a *draft* `ui_cases/*.yaml` you review and approve before it ever
  runs. It's the one command in this engine that calls a model, it always
  discloses the cost and asks before spending it, and everything it
  proposes is a *draft* — it never writes into your real `ui_cases/`
  directly. See `docs/QA_DRAFT_DESIGN.md` for the full design. Every other
  command here, including this one once a draft is approved, stays exactly
  as deterministic as described in the rest of this guide.
- It doesn't fix anything it finds; it only reports.
- Browser checks (see section 7) only look at what a page *does* — errors,
  failed requests, accessibility, and the steps you write. There is no
  automatic discovery of what a page is for, no visual comparison, and no
  judgement of whether an AI's answer is actually good.
- This is version 1: there's no shared dashboard across multiple runs, and
  no automatic notification when something breaks. `qa run --junit-xml`
  (see [Running in CI](#running-in-ci) above) does let you wire it into a
  CI system's own build-pass/fail and test-result display — that part
  doesn't require anything VQA builds itself.

If a real production project's spec has been supplied, ask whoever set this
engine up whether a project folder for it already exists, or whether you
should be the one to create it, following [section 7](#7-setting-up-your-own-project-not-the-demo).
