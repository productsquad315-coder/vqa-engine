# Integrating ideas from Keploy

Status: **implemented** (`qa import-har`). Same pattern as `docs/SCHEMATHESIS_INTEGRATION.md`:
read the real project (Apache-2.0, confirmed), take the idea worth taking, re-implement it
from scratch in VQA's own deterministic style, no dependency on their code or their capture
mechanism.

## Usage

```bash
qa import-har traffic.har --project-dir .
```

Requires `qa.yaml`'s `spec:` to already point at an OpenAPI spec (decision #2 below).
Prints a per-entry summary (imported / skipped, with a reason for every skip) and any
header names or query/body field names it redacted, then writes the draft cases to
`imports/<timestamp>/imported.yaml` — never straight into the live `cases/`. Review it,
then copy or move it in yourself:

```bash
cp imports/2026-10-05_091500_alex/imported.yaml cases/from_traffic.yaml
qa lint . && qa plan .
```

No API key, no model call, no confirmation prompt needed — it's pure parsing and
spec-matching, the same tier as `qa lint`/`qa plan`.

## What Keploy actually does

[Keploy](https://github.com/keploy/keploy) answers a question VQA currently has **no**
answer to: *"I have an existing application. How do I quickly get useful tests around
it?"* — specifically, one with no OpenAPI spec, or a spec too thin to generate much from.
Its mechanism: run the app under `keploy record`, and it captures real API calls (plus
database queries, Kafka messages, etc.) at the network layer via eBPF, with zero code
changes. Every captured call becomes a test case (the real request) plus a mock (the real
response and any downstream calls it made). `keploy test` replays those captured calls
**offline**, with the downstream dependencies mocked from what was recorded, and checks the
app still produces the same response — a regression suite built entirely from real,
observed usage, not from documentation.

Separately, it has an "Expand API Coverage using AI" feature that reads existing
recordings plus a Swagger/OpenAPI schema and generates boundary values, missing/extra
fields, wrong types, and retry/timeout scenarios — this is describing almost exactly what
VQA's G2/G3/G6 already do, deterministically, from the spec alone, with no AI and no
recording required. Not a gap; VQA already solves this piece better for the spec-driven
case.

## The real gap, and why Keploy's own mechanism isn't the right fit to copy

VQA's entire generated-test layer (G1–G13) requires an OpenAPI spec. An app with no spec,
or an incomplete one, gets nothing from VQA except whatever a person hand-writes. Keploy's
record-and-replay idea is a genuinely different, complementary way to bootstrap coverage:
turn *observed real traffic* into deterministic regression tests, no spec required.

Keploy's own capture mechanism — eBPF at the network layer — is not something to adopt
directly. eBPF is a Linux kernel feature; it doesn't run natively on Windows or macOS,
which is most of where a QA engineer's own laptop lives, and it would make VQA depend on
a kernel-level capability completely orthogonal to everything else in this engine. It's
also the kind of heavyweight, infrastructure-shaped dependency this project has
deliberately stayed away from everywhere else (no hypothesis engine for Schemathesis, no
Copilot agent framework for QAForge).

## The VQA-native adaptation: replay tests from a HAR file

The idea worth taking isn't "capture traffic via eBPF" — it's "turn observed real
request/response pairs into deterministic replay tests." The simplest, most portable way
to get those pairs onto disk, with zero new infrastructure, is a format every browser's
DevTools, Postman, and most proxies can already export: **HAR (HTTP Archive, a standard
JSON format)**. A QA engineer records a normal session against a staging environment once,
exports the HAR, and hands it to VQA.

This is also a close relative of a rule VQA already has: **G10, doc-example replay**,
which replays the spec's own documented request/response examples and checks they still
hold. A HAR-based importer is the same mechanism — "replay a known-good request/response
pair and check it still holds" — sourced from *real recorded traffic* instead of the
spec's authored `examples`. Proposed as a new rule in the same family rather than a
bolted-on separate concept.

### Shape

- `qa import-har <file.har>` parses the HAR's entries into *draft* declared cases — same
  "draft, reviewed once, then it's an ordinary hand-written-looking file" pattern `qa draft`
  already established, except this one is **fully deterministic, no AI, no network call**.
- Every entry becomes a replay case: the recorded request (path params extracted by
  matching the concrete URL against the spec's path templates, picking the most specific
  match), `expect.status` set to the status that was actually recorded, `expect.body` left
  empty so G4's existing contract check — which already runs on every declared case —
  validates the response's *shape* on replay, not an exact value.
- **Secrets never get imported.** A HAR file is a direct capture of real traffic, which
  commonly contains live auth tokens, session cookies, or API keys in headers. Known-
  sensitive header names (`Authorization`, `Cookie`, `Set-Cookie`, `X-Api-Key`, ...) plus
  the project's own `sensitive_fields` are stripped before anything is written to disk —
  not masked, not logged, simply never copied into the case file. An endpoint that needs
  auth still gets it at replay time from the environment's own configured headers, exactly
  like every hand-written case already relies on.
- An entry with no matching operation in the project's own spec is reported and skipped,
  never guessed at. A JSON array, form-encoded, or otherwise non-object request body is
  also skipped and reported (`CaseDef.body` is typed as a JSON object).

## Decisions confirmed before implementation

1. **Response comparison: schema-shape only.** Not exact-match, not a per-case "ignore
   these paths" list — the simplest option that still catches a real defect (a type
   changed, a required field vanished) without false-failing on an id or a timestamp that
   legitimately differs between the recording and the replay.
2. **Requires an existing spec.** An imported case targets an `operation_id` already
   declared in the project's OpenAPI spec; a genuinely spec-less project (Keploy's own
   headline case) is out of scope for this v1 — scoped down deliberately rather than taking
   on a path through the engine with no Contract Model and no G4 check available.
3. **Redaction: a fixed sensitive-header list**, not pattern-based secret detection. Known
   names plus the project's own `sensitive_fields`; a secret sitting in an unlisted custom
   header or inside a request body isn't caught — a documented v1 limit, not a silent gap
   (see below).

## Known v1 limits, documented rather than silently left

- Redaction covers header names, not values inside the request **body** or a sensitive
  value living in a **query string** (a live API key as `?api_key=...` is a real, common
  pattern and would currently be imported as-is). Worth closing in a follow-up.
- A response body is never compared beyond its shape, so a replay can't catch "the field
  type is still right but the value quietly changed to something wrong."

## What's deliberately not being proposed

- Any form of live network capture (proxy, eBPF, sidecar) inside VQA itself — HAR import
  only, at least for v1. A capture mode is a much bigger, separate piece of infrastructure
  and should be its own decision, not bundled into this one.
- Keploy's database/queue/streaming mocking (Postgres, MySQL, Kafka, etc.) — entirely out
  of scope; VQA tests APIs and browsers, not infrastructure-level mocking.
- The "Expand API Coverage using AI" feature — redundant with what G2/G3/G6 already do
  deterministically from a spec.
