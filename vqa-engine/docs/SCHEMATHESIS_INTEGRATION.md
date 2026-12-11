# Integrating ideas from Schemathesis

Status: **implemented** (classification refinement, G13). This documents what was reviewed
in [Schemathesis](https://github.com/schemathesis/schemathesis) (MIT-licensed, property-
based OpenAPI/GraphQL testing built on Hypothesis), what was genuinely missing from VQA,
and what was deliberately left out and why. No Schemathesis code or dependency was
vendored — everything here is written from scratch in VQA's own deterministic style,
because Schemathesis's core engine (Hypothesis-driven random generation with shrinking) is
the opposite of VQA's "same input, same output, every run" guarantee. What was worth
taking is the *checklist* of what a mature API fuzzer verifies, not the engine that
verifies it.

## Coverage map

Schemathesis ships a fixed set of built-in response checks
([reference](https://github.com/schemathesis/schemathesis/blob/master/docs/reference/checks.md)).
Mapped against VQA's existing G-rules:

| Schemathesis check | VQA already covers it via | Verdict |
|---|---|---|
| `status_code_conformance` | G4 (openapi-core response validation) | already covered |
| `content_type_conformance` | G4 | already covered |
| `response_schema_conformance` | G4 | already covered |
| `response_headers_conformance` | G4 (openapi-core validates declared response headers) | already covered |
| `max_response_time` | G5 | already covered |
| `negative_data_rejection` | G3 (required-missing), G6 (invalid-value), G12 (malformed-body) | already covered, more precisely (VQA expects one declared status per project, not a broad acceptable set) |
| `positive_data_acceptance` | G1 (happy path) | already covered |
| `missing_required_header` | G3 already tests omitting a required header (header params are in its provenance) | already covered — not a gap |
| `unsupported_method` (405 + `Allow`) | nothing | **real gap — deferred, see below** |
| `allow_header_conformance` | nothing | real gap, lower priority, pairs with the above |
| `ignored_auth` (auth enforcement) | nothing | **real gap — closed: new G13** |
| `use_after_free` (stateful) | nothing structurally equivalent | real gap, deferred, see below |
| `ensure_resource_availability` (stateful) | nothing structurally equivalent | real gap, deferred, see below |
| `not_a_server_error` | partially — see below, this led to a real fix | **led to a classification refinement, not a new rule** |

## What shipped

### 1. Classification refinement: a 5xx on a deliberately-bad request is an application defect

Reading `not_a_server_error`'s rationale against VQA's own `reporting/classification.py`
surfaced a real disagreement. VQA's root-cause classifier treated **every** 5xx response
as `environment/config` ("the service is broken, not the request") — true to the pilot
feedback that justified it (a DynamoDB misconfiguration genuinely was an environment
issue), but too broad: a 500 thrown back at a request VQA built to be deliberately invalid
(a missing required field, a malformed body, a corrupted auth header) is a different
signal entirely — the application's own input handling crashed instead of rejecting the
input cleanly, which is squarely an application bug, and previously got filed as
`environment/config` and **excluded from the Bug Tracking sheet entirely** (only
`application defect` rows get one).

The fix doesn't key off which rule produced the test (G3 vs G6 vs G12 mix rejection-
expecting and acceptance-expecting variants) — it keys off what that *specific* test
expected: if its own expectation was a client-error status or range entirely within
400–499, and the real response was ≥500, that's "expected a clean rejection, got a crash,"
reclassified to `application defect`. A happy-path test's unexpected 500 stays
`environment/config`, exactly as before. See `reporting/classification.py`'s
`_expected_is_client_error_only`.

### 2. G13 — Auth enforcement

Nothing in VQA tested whether a declared security requirement is actually enforced. For
every operation whose effective OpenAPI `security` resolves to exactly one requirement
built only from scheme types VQA knows how to manipulate on the wire (`apiKey` in
`header`, or `http` with `scheme: bearer`/`basic`, both resolving to one or more header
names), two single-fault variants:

- `no_auth` — the request is sent with the relevant header(s) removed (reusing the exact
  `remove_headers` mechanism a declared case's "missing API key" test already uses).
- `invalid_auth` — the request is sent with the header(s) present but set to a garbage
  value.

Both expect `401` or `403` (`status_range: [401, 403]`). An operation whose security
resolves to multiple OR'd alternatives, or to a scheme type not listed above (`oauth2`,
`openIdConnect`, an `apiKey` in `query`/`cookie`), is skipped rather than guessed at — a
partial or wrong probe would manufacture false findings, which costs more trust than the
coverage is worth. This is a documented v1 scope limit, not an oversight.

Requires two small additions to the Contract Model: `Operation.auth_headers` (resolved at
load time from the spec's `security` + `components.securitySchemes`, empty when no
security applies or the scheme type isn't one of the two supported above) and the
resolution logic in `contract/loader.py`.

## What was deliberately not ported (yet)

- **`unsupported_method` / `allow_header_conformance`.** Needs sending a request with an
  HTTP method *different* from the one any declared `Operation` carries — but every
  existing rule's execution path is tied to one specific operation's own fixed
  `.method`, all the way through `execute()`/`transport.send()`. Forcing a method override
  through that path is a real change to shared execution plumbing, not a new rule file
  behind the existing per-operation generator loop. Scoped as its own follow-up rather
  than rushed in alongside G13.
- **`use_after_free` / `ensure_resource_availability` (stateful).** Both need a declared
  *read* operation per resource in `resources.yaml`, not just the `created_by`/`cleanup`
  VQA already has — a real schema extension, not a drop-in rule. Deferred.
- **Everything about Schemathesis's actual generation engine** (Hypothesis-driven random
  input with shrinking, stateful link inference, adaptive learning from responses) was not
  ported at all, on purpose — it's the one part of Schemathesis that's fundamentally
  incompatible with "same input, same output, every run."
