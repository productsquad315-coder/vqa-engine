"""Pydantic v2 models for qa.yaml, resources.yaml and cases/*.yaml.

These models validate *shape* only (types, required fields, internal
consistency). Cross-validation against the Contract Model -- e.g. "does this
operationId actually exist in the spec" -- happens one layer up, in
config/loader.py, so every error from both passes can be reported together.
"""

from __future__ import annotations

from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..safe_names import unsafe_name_reason

# ---------------------------------------------------------------------------
# qa.yaml
# ---------------------------------------------------------------------------


class EnvironmentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The API's base URL. Optional so a UI-only project needn't invent one.
    url: Optional[str] = None
    headers: dict[str, str] = Field(default_factory=dict)
    # G7 cross-tenant isolation: a SECOND, distinct tenant's credentials --
    # required only if any resource in resources.yaml is tenant_scoped.
    # Never used to create anything, only to attempt reading/modifying what
    # the primary tenant (`headers`) created.
    secondary_tenant_headers: dict[str, str] = Field(default_factory=dict)

    def __repr_args__(self):
        # Header values are resolved credentials; keep them out of any repr
        # that reaches a traceback or console.
        for key, value in super().__repr_args__():
            if key in ("headers", "secondary_tenant_headers") and isinstance(value, dict):
                value = {name: "***" for name in value}
            yield key, value


class RootCauseOverrides(BaseModel):
    """Project-specific overrides for the Fail-result root-cause classifier
    (reporting/classification.py): status code or body error-code -> one of
    "auth/credential", "environment/config", "application defect". Anything
    not matched here falls back to the engine's built-in heuristic."""

    model_config = ConfigDict(extra="forbid")

    status: dict[str, str] = Field(default_factory=dict)
    error_code: dict[str, str] = Field(default_factory=dict)


_IMPACT_LEVELS = ("minor", "moderate", "serious", "critical")


class PaginationDef(BaseModel):
    """An opt-in, stable pagination contract for one collection operation."""

    model_config = ConfigDict(extra="forbid")

    operation: str
    page_parameter: str
    page_size_parameter: Optional[str] = None
    first_page: int = 1
    page_size: int = 20
    items_path: str = "$.items"
    item_id_path: str = "$.id"

    @model_validator(mode="after")
    def _valid(self) -> "PaginationDef":
        if self.first_page < 0:
            raise ValueError("first_page must be >= 0")
        if self.page_size <= 0:
            raise ValueError("page_size must be positive")
        if self.page_size_parameter == self.page_parameter:
            raise ValueError("page_size_parameter must differ from page_parameter")
        return self


class AsyncJobPollDef(BaseModel):
    """How an accepted job is read back; ``{id}`` receives the start response ID."""

    model_config = ConfigDict(extra="forbid")
    operation: str
    path: dict[str, Any] = Field(default_factory=dict)
    body: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)


class AsyncJobDef(BaseModel):
    """An explicit start-and-poll recipe for an asynchronous API operation."""

    model_config = ConfigDict(extra="forbid")

    start_operation: str
    job_id_path: str
    poll: AsyncJobPollDef
    status_path: str
    success_statuses: list[str]
    failure_statuses: list[str] = Field(default_factory=list)
    max_attempts: int = 10
    poll_interval_ms: int = 250

    @model_validator(mode="after")
    def _valid(self) -> "AsyncJobDef":
        if not self.success_statuses:
            raise ValueError("success_statuses must list at least one terminal status")
        if set(self.success_statuses) & set(self.failure_statuses):
            raise ValueError("success_statuses and failure_statuses must not overlap")
        if self.max_attempts <= 0 or self.poll_interval_ms < 0:
            raise ValueError("max_attempts must be positive and poll_interval_ms must be >= 0")
        return self

class CostSensitiveOperationDef(BaseModel):
    """An operation that spends real money/credits when called (a paid LLM
    call, a billed cloud compute job). Blocked unconditionally by the plan
    assembler, ahead of every other gate -- read-only mode, a configured
    resource, and even a human-reviewed declared case all defer to this,
    since cost is a different constraint than write-safety."""

    model_config = ConfigDict(extra="forbid")
    operation_id: str
    reason: str


class RateLimitDef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str
    path: dict[str, Any] = Field(default_factory=dict)
    body: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    retry_after_header: str = "Retry-After"
    retry_attempts: int = 1
    retry_statuses: list[int] = Field(default_factory=lambda: [200])
    # The status an API uses to signal rate-limiting on the initial probe.
    # 429 is the HTTP-standard code and remains the default so every
    # existing qa.yaml keeps working unchanged; some APIs (e.g. GitHub's
    # anonymous rate limit) signal it via a different status instead, so
    # a QA engineer can declare that status here rather than the check
    # being unusable against that API.
    expected_status: int = 429
    @model_validator(mode="after")
    def _valid(self) -> "RateLimitDef":
        if self.retry_attempts < 0 or not self.retry_statuses or not self.retry_after_header.strip():
            raise ValueError("retry_attempts must be >= 0 and retry status/header must be configured")
        if not 100 <= self.expected_status <= 599:
            raise ValueError("expected_status must be a valid HTTP status code")
        return self


class MethodEnforcementDef(BaseModel):
    """An opt-in stateless check that an undeclared method is rejected."""

    model_config = ConfigDict(extra="forbid")
    operation: str
    method: Literal["GET", "PUT", "POST", "DELETE", "OPTIONS", "HEAD", "PATCH", "TRACE"]
    expected_status: int = 405
    path: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _valid(self) -> "MethodEnforcementDef":
        if not 100 <= self.expected_status <= 599:
            raise ValueError("expected_status must be a valid HTTP status code")
        return self


class CollectionInvariantDef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str
    query: dict[str, Any] = Field(default_factory=dict)
    items_path: str = "$.items"
    item_id_path: str = "$.id"
    filter_field_path: Optional[str] = None
    filter_value: Any = None
    sort_field_path: Optional[str] = None
    sort_direction: Literal["asc", "desc"] = "asc"
    @model_validator(mode="after")
    def _valid(self) -> "CollectionInvariantDef":
        if (self.filter_field_path is None) != (self.filter_value is None):
            raise ValueError("filter_field_path and filter_value must be configured together")
        return self

class TransitionStepDef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str
    path: dict[str, Any] = Field(default_factory=dict)
    body: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)


class TransitionWorkflowDef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resource: str
    setup: list[TransitionStepDef] = Field(default_factory=list)
    allowed: TransitionStepDef
    forbidden: TransitionStepDef
    forbidden_status: int = 409
    final_expect: dict[str, Any]

    @model_validator(mode="after")
    def _valid(self) -> "TransitionWorkflowDef":
        if "status" not in self.final_expect and "status_range" not in self.final_expect:
            raise ValueError("final_expect requires `status` or `status_range`")
        return self


class ExternalIntegrationDef(BaseModel):
    """An opt-in external QA engine that writes a supported report format.

    Commands are argument lists, never shell strings. This keeps execution
    portable and avoids shell interpolation while still allowing established
    tools to remain independently installed and versioned.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    command: list[str]
    format: Literal["junit", "sarif", "zap_json", "k6", "playwright"] = "junit"
    # Declares what an external JUnit-producing specialist covers. Govi Testing Engine does
    # not embed those protocol runtimes; it preserves their evidence under a
    # clear, filterable protocol label in results and Excel instead.
    api_protocol: Optional[Literal["rest", "graphql", "grpc", "asyncapi", "pact", "webhook"]] = None
    # Playwright Test (JavaScript/TypeScript) has a rich JSON reporter. The
    # other language ecosystems use their normal runner's JUnit output but
    # are tagged here so Govi Testing Engine reports them as Playwright browser suites.
    playwright_language: Optional[
        Literal["javascript-typescript", "python", "java", "dotnet"]
    ] = None
    browser_framework: Optional[
        Literal["playwright", "selenium", "cypress", "puppeteer"]
    ] = None
    framework_language: Optional[str] = None
    output_kind: Literal["file", "directory"] = "file"
    # SARIF findings at or above this level fail the Govi Testing Engine run. Suppressed
    # findings never fail. Ignored for JUnit, whose own case statuses apply.
    sarif_fail_on: Literal["note", "warning", "error", "never"] = "warning"
    # OWASP ZAP Traditional JSON alerts at or above this risk fail the run.
    zap_fail_on: Literal["low", "medium", "high", "never"] = "medium"
    timeout_seconds: int = Field(default=900, ge=1, le=86400)
    required: bool = True
    env: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _valid(self) -> "ExternalIntegrationDef":
        if not self.name.strip():
            raise ValueError("name must be non-empty")
        if not self.command or not all(part.strip() for part in self.command):
            raise ValueError("command must be a non-empty list of non-empty arguments")
        output_targets = [*self.command, *self.env.values()]
        if not any("{output}" in value for value in output_targets):
            raise ValueError(
                "command or env must include {output}, where the tool will write its report"
            )
        if self.format == "playwright" and self.playwright_language not in {
            None,
            "javascript-typescript",
        }:
            raise ValueError(
                "format playwright is the Playwright Test JSON format and requires "
                "playwright_language: javascript-typescript"
            )
        if self.playwright_language and self.format not in {"junit", "playwright"}:
            raise ValueError("playwright_language is supported only with junit or playwright format")
        if self.playwright_language:
            if self.browser_framework not in {None, "playwright"}:
                raise ValueError("playwright_language conflicts with a non-Playwright browser_framework")
            self.browser_framework = "playwright"
            self.framework_language = self.framework_language or self.playwright_language
        if self.format == "playwright":
            if self.browser_framework not in {None, "playwright"}:
                raise ValueError("format playwright requires browser_framework: playwright")
            self.browser_framework = "playwright"
            self.framework_language = self.framework_language or "javascript-typescript"
        if self.browser_framework and self.format not in {"junit", "playwright"}:
            raise ValueError("browser_framework is supported only with junit or playwright format")
        if self.browser_framework in {"selenium", "cypress", "puppeteer"} and self.format != "junit":
            raise ValueError(f"browser_framework {self.browser_framework} requires format: junit")
        if self.output_kind == "directory" and self.format != "junit":
            raise ValueError("output_kind: directory is supported only for JUnit integrations")
        return self


class QAConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Optional for a project not yet pointed at a contract; when a spec IS
    # given, validation_error_status is still required (checked below).
    spec: Optional[str] = None
    environments: dict[str, EnvironmentConfig]
    validation_error_status: Optional[int] = None
    summary_threshold: int = 10
    # Extra header/body-field names to redact, beyond the engine's built-in
    # defaults (authorization, any field literally named token/api_key/etc).
    # See execution/redact.py.
    sensitive_fields: list[str] = Field(default_factory=list)
    # G5 latency: optional per-operation thresholds in milliseconds. An
    # operation with no entry here is never latency-failed (elapsed time is
    # still always recorded).
    latency_thresholds_ms: dict[str, float] = Field(default_factory=dict)
    # Coverage Gate: operationIds explicitly exempted from the "every
    # operation must have at least one test" rule. Use sparingly -- this is
    # the opt-out, not the default.
    coverage_exceptions: list[str] = Field(default_factory=list)
    # Operations that spend real money/credits (a paid LLM call, a billed
    # cloud job). Blocked unconditionally -- see CostSensitiveOperationDef.
    cost_sensitive_operations: list[CostSensitiveOperationDef] = Field(default_factory=list)
    # Optional strict-CI promotion for evidence-backed coverage guidance.
    # Empty preserves advisory-only behavior; each named category must have
    # zero remaining guidance entries before plan/run may proceed.
    coverage_guidance_required: list[Literal[
        "negative_input", "auth_enforcement", "auth_contract", "async_job",
        "rate_limit", "pagination", "collection_invariant", "resource_lifecycle",
        "state_transition",
    ]] = Field(default_factory=list)
    # G11 error envelope contract: an inline JSON Schema every 4xx/5xx
    # response body is checked against, in addition to (not instead of) the
    # per-operation schema G4 already checks. Catches a field the spec
    # documents as part of every error (e.g. retry_after) but that an
    # individual operation's response schema fails to require. None (the
    # default) disables this check entirely.
    error_envelope_schema: Optional[dict[str, Any]] = None
    # Reporting root-cause classification overrides -- see RootCauseOverrides.
    failure_categories: RootCauseOverrides = Field(default_factory=RootCauseOverrides)
    # G8 idempotency/repeat-action: the status expected when a mutating
    # operation is called a second time with the EXACT SAME request.
    # Overridable per-resource (ResourceDef.idempotency_conflict_status,
    # for an operation that's a resource's created_by); this is the
    # fallback for everything else. None (the default) disables G8
    # entirely for an operation with no override either -- never guessed.
    idempotency_conflict_status: Optional[int] = None
    # G8 idempotency: operationIds explicitly exempted from repeat-call
    # generation entirely, same coverage_exceptions-style opt-out as above --
    # for an operation where calling it twice is harmless by design (e.g. a
    # repair/export job that is legitimately safe to re-trigger), not a
    # defect to be caught. Use sparingly and only when that's a reviewed,
    # deliberate characteristic of the operation, not a default.
    idempotency_exceptions: list[str] = Field(default_factory=list)
    # G15 pagination invariants are opt-in: the spec rarely says which query
    # parameter names and response array make a collection's pages stable.
    pagination: list[PaginationDef] = Field(default_factory=list)
    async_jobs: list[AsyncJobDef] = Field(default_factory=list)
    rate_limits: list[RateLimitDef] = Field(default_factory=list)
    method_enforcement: list[MethodEnforcementDef] = Field(default_factory=list)
    collection_invariants: list[CollectionInvariantDef] = Field(default_factory=list)
    # Specialist open-source tools can run beside Govi Testing Engine and feed their JUnit
    # evidence into the same results.json and Excel report. Govi Testing Engine owns the
    # orchestration/reporting contract, not each specialist engine.
    integrations: list[ExternalIntegrationDef] = Field(default_factory=list)

    @model_validator(mode="after")
    def _at_least_one_environment(self) -> "QAConfig":
        if not self.environments:
            raise ValueError("at least one environment must be declared")
        return self

    @model_validator(mode="after")
    def _environment_names_are_safe_file_names(self) -> "QAConfig":
        # The name selects data/env/<name>.yaml and appears in run folders.
        # Spaces and non-ASCII letters are fine; separators, control characters,
        # Windows device names and trailing dots are not.
        for name in self.environments:
            reason = unsafe_name_reason(str(name), max_length=64)
            if reason:
                raise ValueError(f"environment name {name!r} {reason}")
        folded = [str(n).casefold() for n in self.environments]
        if len(folded) != len(set(folded)):
            raise ValueError("environment names must be unique ignoring letter case (they select files on disk)")
        return self

    @model_validator(mode="after")
    def _spec_needs_validation_status(self) -> "QAConfig":
        if self.spec is not None and self.validation_error_status is None:
            raise ValueError(
                "validation_error_status is required when `spec` is set "
                "(the status your API returns for a bad request, e.g. 400 or 422)"
            )
        return self

    @model_validator(mode="after")
    def _unique_integration_names(self) -> "QAConfig":
        names = [item.name.casefold() for item in self.integrations]
        if len(names) != len(set(names)):
            raise ValueError("integrations must have unique names (case-insensitive)")
        return self

    @model_validator(mode="after")
    def _unique_required_guidance_categories(self) -> "QAConfig":
        if len(self.coverage_guidance_required) != len(set(self.coverage_guidance_required)):
            raise ValueError("coverage_guidance_required must not list a category more than once")
        return self


# ---------------------------------------------------------------------------
# resources.yaml
# ---------------------------------------------------------------------------


class CleanupDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: str
    path: dict[str, str] = Field(default_factory=dict)
    body: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, str] = Field(default_factory=dict)


class LifecycleUpdateDef(BaseModel):
    """Reviewed mutation inside a full resource lifecycle journey."""

    model_config = ConfigDict(extra="forbid")
    operation: str
    path: dict[str, Any] = Field(default_factory=dict)
    body: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)
    expect: dict[str, Any]

    @model_validator(mode="after")
    def _expect_status_is_configured(self) -> "LifecycleUpdateDef":
        if ("status" in self.expect) == ("status_range" in self.expect):
            raise ValueError("expect must contain exactly one of `status` or `status_range`")
        return self


class LifecycleDef(BaseModel):
    """Opt-in G14 resource lifecycle checks."""

    model_config = ConfigDict(extra="forbid")

    not_found_status: int = 404
    update: Optional[LifecycleUpdateDef] = None
    final_expect: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def _update_requires_final_expect(self) -> "LifecycleDef":
        if (self.update is None) != (self.final_expect is None):
            raise ValueError("lifecycle update and final_expect must be configured together")
        if self.final_expect is not None and (
            ("status" in self.final_expect) == ("status_range" in self.final_expect)
        ):
            raise ValueError("final_expect must contain exactly one of `status` or `status_range`")
        return self


class GeneratedIdDef(BaseModel):
    """Part 1 of the client-settable-id fix (see plan/fixture_proposals.py).

    When a create operation's request body accepts an id-shaped field from
    the CLIENT rather than generating it server-side, a later read succeeding
    never proves it is reading back what this exact create just made -- it
    could just as easily be reading something that already existed. Rather
    than leave that create -> read link unresolved, Govi Testing Engine generates a fresh,
    obviously-test value for `field` itself (see
    execution/fixtures.generate_test_id_value), injects it into the create
    request, and uses that EXACT value as this resource's id -- there is no
    more ambiguity, because Govi Testing Engine chose the id.
    """

    model_config = ConfigDict(extra="forbid")

    field: str  # top-level request-body field name the generated value fills
    kind: Literal["uuid", "integer"] = "uuid"

    @model_validator(mode="after")
    def _valid(self) -> "GeneratedIdDef":
        if not self.field.strip():
            raise ValueError("resources.<name>.generated_id.field must name a request-body field")
        return self


class ResourceDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    created_by: list[str]
    id: str  # JSONPath-like pointer into the create response, e.g. "$.code_id"
    cleanup: CleanupDef
    # Part 1 (see GeneratedIdDef): when set, FixtureBuilder generates and
    # injects this resource's id into the create request itself instead of
    # trusting the create response to echo back a client-settable field.
    generated_id: Optional[GeneratedIdDef] = None
    # G7 cross-tenant isolation (opt-in per resource).
    tenant_scoped: bool = False
    # How to read this resource back by id -- same {operation, path, query,
    # body} shape as `cleanup`, "{id}" substituted the same way. Required
    # when tenant_scoped is true (enforced in config/loader.py, where the
    # Contract Model is available to validate the operationId too).
    read: Optional[CleanupDef] = None
    # G14: create -> read -> delete -> confirm not-found. Requires `read`.
    lifecycle: Optional[LifecycleDef] = None
    # G8 idempotency: overrides qa.yaml's top-level idempotency_conflict_status
    # for an operation that's THIS resource's created_by (e.g. a resource
    # whose double-create conflict differs from the project's general
    # mutating-operation default).
    idempotency_conflict_status: Optional[int] = None

    @model_validator(mode="after")
    def _created_by_non_empty(self) -> "ResourceDef":
        if not self.created_by:
            raise ValueError("created_by must list at least one operationId")
        return self

    @model_validator(mode="after")
    def _tenant_scoped_requires_read(self) -> "ResourceDef":
        if self.tenant_scoped and self.read is None:
            raise ValueError("tenant_scoped: true requires `read` to be configured")
        return self

    @model_validator(mode="after")
    def _lifecycle_requires_read(self) -> "ResourceDef":
        if self.lifecycle is not None and self.read is None:
            raise ValueError("lifecycle requires `read` to be configured")
        return self


class FixtureStep(BaseModel):
    """One call in a named fixture's build sequence."""

    model_config = ConfigDict(extra="forbid")

    operation: str
    path: dict[str, Any] = Field(default_factory=dict)
    body: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _allow_bare_operation_id(cls, data: Any) -> Any:
        # `fixtures: { code: [provisionCode] }` -- a bare string is shorthand
        # for {operation: provisionCode}.
        if isinstance(data, str):
            return {"operation": data}
        return data


class TransactionalIntegrityOverride(BaseModel):
    """The request override applied to the injected step -- same
    {path, body, query} shape as FixtureStep's own override, merged on top
    of it. Whether this override is actually invalid is checked at RUN
    time (the injected call is expected to fail; if it doesn't, that's
    itself a reportable Fail) rather than guessed at config-load time."""

    model_config = ConfigDict(extra="forbid")

    path: dict[str, Any] = Field(default_factory=dict)
    body: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)


class TransactionalIntegrityCheck(BaseModel):
    """A post-recovery read whose expectation describes the invariant to verify."""

    model_config = ConfigDict(extra="forbid")

    operation: str
    path: dict[str, Any] = Field(default_factory=dict)
    body: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)
    expect: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _expect_status_is_configured(self) -> "TransactionalIntegrityCheck":
        has_status = "status" in self.expect
        has_range = "status_range" in self.expect
        if has_status == has_range:
            raise ValueError("expect must contain exactly one of `status` or `status_range`")
        return self

class TransactionalIntegrityDef(BaseModel):
    """G9: forces one step of a named fixture to fail, then checks the
    fixture doesn't leave stuck/orphaned state behind."""

    model_config = ConfigDict(extra="forbid")

    after_step: int  # 0-indexed: steps[0..after_step] run normally; steps[after_step+1] gets `override`
    override: TransactionalIntegrityOverride
    # A documented, non-stuck conflict status that's an ACCEPTABLE outcome
    # for retrying the failed step (besides a clean 2xx recovery). None
    # (the default) means only a clean recovery counts as Pass.
    acceptable_conflict_status: Optional[int] = None
    # Optional direct state verification after the retry. Without this, G9
    # only proves that the operation can be retried; it cannot detect an
    # orphaned side effect that does not prevent the retry from succeeding.
    state_check: Optional[TransactionalIntegrityCheck] = None

    @model_validator(mode="after")
    def _after_step_non_negative(self) -> "TransactionalIntegrityDef":
        if self.after_step < 0:
            raise ValueError("after_step must be >= 0")
        return self


class ResourcesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resources: dict[str, ResourceDef] = Field(default_factory=dict)
    fixtures: dict[str, list[FixtureStep]] = Field(default_factory=dict)
    # bind: global_field_path -> fixture_name, OR operationId -> {field_path: fixture_name}
    bind: dict[str, Union[str, dict[str, str]]] = Field(default_factory=dict)
    # G9 partial-failure/transactional integrity (opt-in per fixture).
    transactional_integrity: dict[str, TransactionalIntegrityDef] = Field(default_factory=dict)
    transitions: list[TransitionWorkflowDef] = Field(default_factory=list)

    def resolve_binding(self, operation_id: str, field_path: str) -> Optional[str]:
        """Which fixture (if any) fills this field for this operation.

        A per-operation binding (keyed by operationId) takes precedence over
        a global one (keyed by the bare field path, e.g. "path.code_id").
        """
        per_op = self.bind.get(operation_id)
        if isinstance(per_op, dict):
            fixture = per_op.get(field_path)
            if fixture is not None:
                return fixture
        global_rule = self.bind.get(field_path)
        if isinstance(global_rule, str):
            return global_rule
        return None


# ---------------------------------------------------------------------------
# cases/*.yaml
# ---------------------------------------------------------------------------


class ExpectBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: int
    body: dict[str, Any] = Field(default_factory=dict)


class AllExcept(BaseModel):
    """``operations: {all_except: [opId, ...]}`` -- every operation but these."""

    model_config = ConfigDict(extra="forbid")

    all_except: list[str]


class WorkflowStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: str
    path: dict[str, Any] = Field(default_factory=dict)
    body: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)
    headers: dict[str, Any] = Field(default_factory=dict)  # set/override a header's value
    remove_headers: list[str] = Field(default_factory=list)  # applied first; `headers` can re-add
    save: dict[str, str] = Field(default_factory=dict)  # local_name -> "$.json.path"
    expect: Optional[ExpectBlock] = None


class CaseDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    operation: Optional[str] = None
    operations: Optional[Union[list[str], AllExcept]] = None
    workflow: Optional[list[WorkflowStep]] = None

    remove_headers: list[str] = Field(default_factory=list)  # applied first; `headers` can re-add
    body: dict[str, Any] = Field(default_factory=dict)
    path: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)
    headers: dict[str, Any] = Field(default_factory=dict)  # set/override a header's value

    expect: Optional[ExpectBlock] = None
    cleanup: Optional[CleanupDef] = None
    source: Optional[str] = None
    # Optional test-management evidence retained with the executable case.
    # These fields never change pass/fail logic.
    severity: Optional[Literal["critical", "high", "medium", "low"]] = None
    priority: Optional[Literal["P0", "P1", "P2", "P3"]] = None
    preconditions: list[str] = Field(default_factory=list)
    expected_state: Optional[str] = None
    failure_assertions: list[str] = Field(default_factory=list)
    evidence: list[Literal["request_response", "screenshot", "trace", "console", "network"]] = Field(default_factory=list)

    @model_validator(mode="after")
    def _exactly_one_shape(self) -> "CaseDef":
        shapes = [self.operation is not None, self.operations is not None, self.workflow is not None]
        if sum(shapes) != 1:
            raise ValueError(
                "a case must declare exactly one of `operation`, `operations`, or `workflow`"
            )
        if (self.operation is not None or self.operations is not None) and self.expect is None:
            raise ValueError(
                "a case using `operation`/`operations` must declare `expect`"
            )
        if self.workflow is not None and len(self.workflow) == 0:
            raise ValueError("`workflow` must have at least one step")
        if self.cleanup is not None and self.workflow is None:
            # Only a workflow can `save` a created id for cleanup to use, and
            # only the workflow runner executes it. Accepting the field here
            # would silently skip the cleanup the author believes will run.
            raise ValueError(
                "`cleanup` is only supported on a `workflow` case; for a single-operation "
                "write, map the created resource and its cleanup in resources.yaml"
            )
        return self

    @property
    def is_expandable(self) -> bool:
        return self.operations is not None

    def expand_operation_ids(self, all_operation_ids: list[str]) -> list[str]:
        """Resolve `operations` against the full operationId list, in spec order."""
        if isinstance(self.operations, AllExcept):
            excluded = set(self.operations.all_except)
            return [op for op in all_operation_ids if op not in excluded]
        if isinstance(self.operations, list):
            return list(self.operations)
        return []


# ---------------------------------------------------------------------------
# commitments.yaml (optional) -- business commitments, each linked to the
# test case IDs that verify it. Feeds the report's Requirements/Commitments
# Coverage table (reporting/excel.py). A project with no commitments.yaml
# simply gets a sheet saying so -- this is opt-in, not required.
# ---------------------------------------------------------------------------


class CommitmentDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    text: str
    test_ids: list[str] = Field(default_factory=list)
    notes: str = ""


class CommitmentsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commitments: list[CommitmentDef] = Field(default_factory=list)
