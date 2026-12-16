# Govi Testing Engine config schema — read this instead of relying on memory

Every field here is copied directly from `src/vqa/config/models.py` in the Govi Testing Engine repo, not reconstructed from examples. If you have file access to the actual engine checkout, re-read that file instead of trusting this copy — it's the ground truth; this is a snapshot of it. If you don't have file access (a bare Claude.ai chat), this is the best available substitute for reading the source yourself, and the one place in this skill written to be complete rather than illustrative.

Every model below rejects unknown fields (`extra="forbid"` in Pydantic) — a typo'd field name fails loudly at config-load time with a clear error, not silently. That's Govi Testing Engine's own design, not a limitation to work around.

## `qa.yaml` top level (`QAConfig`)

| Field | Type | Notes |
|---|---|---|
| `spec` | `str \| null` | Path to the contract file |
| `environments` | `dict[str, EnvironmentConfig]` | Required — at least one environment |
| `validation_error_status` | `int \| null` | The status this API uses for validation errors (commonly 400 or 422) |
| `summary_threshold` | `int` | Default 10 |
| `sensitive_fields` | `list[str]` | Extra field/header names to redact, **on top of** the built-in defaults (see "Redaction" below) |
| `latency_thresholds_ms` | `dict[operationId, float]` | Per-operation; an operation with no entry is never latency-failed |
| `coverage_exceptions` | `list[operationId]` | Opt-out of the "every operation needs ≥1 test" coverage gate. **Does not block or unblock anything — purely suppresses a warning.** Confirmed this session: declaring an operation here has zero effect on whether its tests execute. |
| `cost_sensitive_operations` | `list[CostSensitiveOperationDef]` | See below — this one DOES block execution, unconditionally |
| `coverage_guidance_required` | `list[one of: negative_input, auth_enforcement, auth_contract, async_job, rate_limit, pagination, collection_invariant, resource_lifecycle, state_transition]` | Opt-in strict-CI promotion |
| `error_envelope_schema` | `dict \| null` | Inline JSON Schema every 4xx/5xx body is checked against, in addition to the per-operation schema |
| `idempotency_conflict_status` | `int \| null` | Expected status when a mutating op is called twice identically; `null` disables this check entirely (never guessed) |
| `idempotency_exceptions` | `list[operationId]` | Opt-out of idempotency-repeat generation for an operation where calling it twice is deliberately harmless |
| `pagination` | `list[PaginationDef]` | Opt-in per-collection pagination invariants |
| `async_jobs` | `list[AsyncJobDef]` | See below |
| `rate_limits` | `list[RateLimitDef]` | See below |
| `method_enforcement` | `list[MethodEnforcementDef]` | See below |
| `collection_invariants` | `list[CollectionInvariantDef]` | See below |
| `integrations` | `list[ExternalIntegrationDef]` | External JUnit/SARIF/k6 tool results merged into the same report |

### `environments.<name>` (`EnvironmentConfig`)

```yaml
environments:
  default:
    url: https://api.example.com        # optional, for a UI-only project
    headers:                            # merged into every request
      x-api-key: "${secret:NAME}"       # never a literal secret value
    secondary_tenant_headers: {}        # a SECOND tenant's creds, only for G7 cross-tenant checks
```

### `cost_sensitive_operations` (`CostSensitiveOperationDef`)

```yaml
cost_sensitive_operations:
  - operation_id: ingest_ingest_post
    reason: "Likely LLM/embedding call -- unconfirmed, treat as paid"
```
Exactly two fields: `operation_id`, `reason` — both required, nothing else allowed. **This is checked first, ahead of every other gate in the plan assembler** — ahead of read-only mode, ahead of a configured `resources.yaml` entry, ahead of a human-reviewed single-operation case. Nothing unblocks a cost-sensitive operation except removing it from this list.

### `async_jobs` (`AsyncJobDef`)

```yaml
async_jobs:
  - start_operation: submitPipeline
    job_id_path: $.job_id              # JSONPath into the START operation's response
    poll:
      operation: getPipelineStatus
      path:
        job_name: "{id}"               # bare {id}, same substitution as resources.yaml's cleanup
    status_path: $.status              # JSONPath into the POLL operation's response
    success_statuses: ["Completed"]    # required, at least one -- never guessed
    failure_statuses: ["Failed"]       # optional, must not overlap success_statuses
    max_attempts: 10                   # default 10
    poll_interval_ms: 250              # default 250
```

## `resources.yaml` (`ResourcesConfig`)

```yaml
resources:
  <name>:
    created_by: [<operationId>, ...]   # required, at least one
    id: $.<field>                      # JSONPath into the CREATE response
    cleanup:                           # REQUIRED -- no version of this file skips it
      operation: <deleteOperationId>
      path: {<param>: "{id}"}          # bare {id} -- NOT ${id}; that's workflow-case syntax, different mechanism
      body: {}
      query: {}
    generated_id:                      # optional -- only if the create op accepts a CLIENT-supplied id
      field: <body field name>
      kind: uuid | integer             # default uuid
    tenant_scoped: false                # G7 cross-tenant isolation opt-in; requires `read` if true
    read:                               # same {operation, path, body, query} shape as cleanup
      operation: <getOperationId>
      path: {<param>: "{id}"}
    lifecycle:                          # G14 create->read->delete->confirm-404; requires `read`
      not_found_status: 404
      update: {operation: ..., path: {}, body: {}, query: {}, expect: {status: 200}}
      final_expect: {status: 404}
    idempotency_conflict_status: 409    # overrides qa.yaml's top-level value for THIS resource's create op

fixtures:
  <name>: [<operationId>, ...]         # a bare string is shorthand for {operation: <id>}

bind:
  path.<param>: <name>                 # global: applies to every operation with this path param
  <operationId>:
    path.<param>: <name>               # per-operation override, takes precedence over the global rule
```

**The split that caused real time loss this session, 3 separate times**: `resources:` wires ownership (create → id → cleanup). `fixtures:`/`bind:` wires which operations get that resource's id substituted into their own path parameters. They are two different mechanisms. Declaring only `resources:` leaves every *consumer* operation (`getWidget`, `deleteWidget`, etc.) still blocked on "needs a bound fixture" — `bind` resolves names against `fixtures:`, never directly against `resources:`, so the same `<name>` has to appear under both.

## `cases/*.yaml` (`CaseDef`)

A case declares **exactly one** of `operation`, `operations`, or `workflow` — never more than one, never zero.

```yaml
- name: <label>                        # required
  operation: <operationId>             # single op -- the ONLY shape that bypasses the cleanup gate
  # -- OR --
  operations: [<operationId>, ...]     # fan-out -- does NOT bypass the cleanup gate, each expands separately
  # -- OR --
  operations: {all_except: [<operationId>, ...]}
  # -- OR --
  workflow:                            # multi-step -- bypasses the gate only if it declares `cleanup`
    - operation: <operationId>
      path: {}
      body: {}
      query: {}
      headers: {}                      # set/override a header's value
      remove_headers: []               # applied first; headers can re-add
      save: {<local_name>: "$.<json.path>"}   # capture a value from THIS step's response
      expect: {status: 200}            # ExpectBlock -- status (required) + body (optional)

  # fields below apply to `operation`/`operations` only, not `workflow`:
  path: {}
  body: {}
  query: {}
  headers: {}
  remove_headers: []
  expect: {status: 200}                # REQUIRED whenever using operation/operations

  cleanup:                             # ONLY valid alongside `workflow` -- rejected otherwise
    operation: <operationId>
    path: {}
    body: {}
    query: {}

  # optional, never change pass/fail logic -- test-management metadata only:
  severity: critical | high | medium | low
  priority: P0 | P1 | P2 | P3
  preconditions: []
  expected_state: null
  failure_assertions: []
  evidence: [request_response, screenshot, trace, console, network]
```

Reference a `workflow` step's captured value in a later step with `${local_name}` (curly-brace-dollar syntax) — this is the ONE place `${...}` is correct. `resources.yaml`'s `cleanup.path`/`read.path` use bare `{id}` instead — a different mechanism, different syntax, easy to cross-wire.

## The plan-assembler gate order (why a test is Blocked, in the order checks actually run)

1. **Cost policy** (`cost_sensitive_operations`) — unconditional, checked first, overrides everything below including a human-reviewed case.
2. **Mutation safety** (`-r`/read-only, then ownership/cleanup) — a write needs either read-only to be off AND (a configured resource, OR a fixture-bound consumer, OR a single-operation declared case) to be allowed at all.
3. **Secondary-resource policy** — even an otherwise-allowed write gets Blocked if its own response plausibly contains a second, different id-shaped field that nothing in `resources.yaml` accounts for (added this session; catches a write that consumes one owned resource but creates an unrelated second one, e.g. a widget action that also spawns an untracked job).

Every Blocked test's `metadata.blocked_category` (when this engine checkout has it) is one of exactly three strings: `"quick_fix"`, `"needs_decision"`, `"policy_excluded"` — never anything else, and the categorization logic defaults to `"needs_decision"` (the cautious choice) for any reason text it doesn't specifically recognize.
