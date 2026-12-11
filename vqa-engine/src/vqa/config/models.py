"""Pydantic v2 models for qa.yaml, resources.yaml and cases/*.yaml.

These models validate *shape* only (types, required fields, internal
consistency). Cross-validation against the Contract Model -- e.g. "does this
operationId actually exist in the spec" -- happens one layer up, in
config/loader.py, so every error from both passes can be reported together.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

# ---------------------------------------------------------------------------
# qa.yaml
# ---------------------------------------------------------------------------


class EnvironmentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The API's base URL. Optional so a UI-only project needn't invent one.
    url: Optional[str] = None
    # The web UI's base URL (browser checks / declared UI cases).
    ui_url: Optional[str] = None
    headers: dict[str, str] = Field(default_factory=dict)
    # G7 cross-tenant isolation: a SECOND, distinct tenant's credentials --
    # required only if any resource in resources.yaml is tenant_scoped.
    # Never used to create anything, only to attempt reading/modifying what
    # the primary tenant (`headers`) created.
    secondary_tenant_headers: dict[str, str] = Field(default_factory=dict)


class RootCauseOverrides(BaseModel):
    """Project-specific overrides for the Fail-result root-cause classifier
    (reporting/classification.py): status code or body error-code -> one of
    "auth/credential", "environment/config", "application defect". Anything
    not matched here falls back to the engine's built-in heuristic."""

    model_config = ConfigDict(extra="forbid")

    status: dict[str, str] = Field(default_factory=dict)
    error_code: dict[str, str] = Field(default_factory=dict)


_IMPACT_LEVELS = ("minor", "moderate", "serious", "critical")


class UIAccessibilityAccept(BaseModel):
    """One accepted (pre-approved) accessibility finding: a known issue that
    should stop failing every run without hiding it from the report. Matching
    is deliberately narrow -- a rule id is required, so nothing ever accepts
    "any a11y issue"; `page` and `target` narrow it further, to a specific
    page and/or a specific element (substring match against axe's own target
    selector, e.g. "footer" or "#legacy-widget"). An accepted finding that
    still matches is reported as accepted, not silently dropped, and `expires`
    (optional, YYYY-MM-DD) makes it fail again past that date -- so an
    "accepted forever and forgotten" issue doesn't quietly outlive its reason."""

    model_config = ConfigDict(extra="forbid")

    rule: str  # an axe-core rule id, e.g. "color-contrast", "image-alt"
    page: Optional[str] = None  # which page this applies to; omitted = any page
    target: Optional[str] = None  # substring match on the element's selector; omitted = any element for this rule
    reason: Optional[str] = None  # why this is accepted, shown nowhere but the YAML -- for humans
    expires: Optional[date] = None  # past this date the finding fails again, forcing a revisit

    @model_validator(mode="after")
    def _valid(self) -> "UIAccessibilityAccept":
        if not self.rule.strip():
            raise ValueError("ui.a11y_accepted[].rule must be a non-empty axe-core rule id (e.g. 'color-contrast')")
        if self.page is not None and not self.page.startswith("/"):
            raise ValueError(f"ui.a11y_accepted[].page is a path starting with '/', got {self.page!r}")
        return self


class LoginDef(BaseModel):
    """`ui.login`: a one-time step sequence that signs in before any check or
    case runs, so an app that sits entirely behind auth (the common shape of
    an existing product, not a from-scratch one) doesn't need every single
    declared case to repeat its own login flow. Same step vocabulary as a
    declared case's `steps` -- including `${secret:NAME}` for credentials,
    resolved only at the moment it's typed, never written to a plan or a
    report.

    Runs once per `qa run`, lazily, the first time any check needs a page.
    What it produces (cookies/localStorage, via Playwright's own
    `storage_state`) is held in a temp directory for that run only and
    deleted when the run ends -- never written into the project, the report,
    or any other run artifact. If it fails, every check/case that needed a
    page is reported Blocked with the login step that failed, not a
    confusing unrelated failure on whatever it tried to check next."""

    model_config = ConfigDict(extra="forbid")

    steps: list[dict[str, Any]]

    @model_validator(mode="after")
    def _valid_steps(self) -> "LoginDef":
        from ..ui.steps import normalize_step

        if not self.steps:
            raise ValueError("ui.login.steps needs at least one step")
        normalized = []
        for index, raw in enumerate(self.steps):
            try:
                normalized.append(normalize_step(raw))
            except ValueError as exc:
                raise ValueError(f"ui.login.steps[{index}]: {exc}") from exc
        self.steps = normalized
        return self


class UIConfig(BaseModel):
    """qa.yaml's `ui:` section: which pages get the zero-authoring browser
    checks, and how strict they are."""

    model_config = ConfigDict(extra="forbid")

    pages: list[str] = Field(default_factory=lambda: ["/"])
    # Signs in once per run, before the first page is needed; every
    # subsequent check/case starts already authenticated. None (default) = no
    # login -- every page check runs exactly as it does today.
    login: Optional[LoginDef] = None
    # Which of `pages` get the zero-authoring checks run WITHOUT the saved
    # session, even when `login` is configured -- for a page that must also
    # be verified as a logged-out visitor sees it (a public landing page, a
    # login page itself). Ignored entirely when `login` is not set (there is
    # no session to skip).
    anonymous_pages: list[str] = Field(default_factory=list)
    # Mobile viewport and multi-browser coverage: a list of Playwright's own
    # built-in device names (e.g. "Desktop Chrome", "iPhone 13", "Desktop
    # Firefox") -- each bundles a viewport, user agent, touch/scale settings,
    # and which browser engine it implies, so there's no separate schema to
    # invent for any of that. Empty (the default) keeps today's behavior
    # exactly: one headless Chromium Desktop run, no device suffix on any
    # test_id. Non-empty: EVERY page check and declared case runs once per
    # listed device, test_id suffixed with the device's name (e.g.
    # "ui.page.root.loads.iphone_13"). A device name only the browser driver
    # knows about is checked at run time, not here -- validating it here
    # would need to launch a browser during config load, which qa lint/plan
    # never otherwise do.
    devices: list[str] = Field(default_factory=list)
    a11y: bool = True
    # Accessibility violations at or above this axe impact fail the check.
    a11y_min_impact: Literal["minor", "moderate", "serious", "critical"] = "serious"
    # Known, pre-approved findings that should stop failing every run (a
    # pre-existing contrast issue someone's already signed off on, say).
    # Still counted and shown in the report as "accepted", never just hidden.
    a11y_accepted: list[UIAccessibilityAccept] = Field(default_factory=list)
    # Regexes: console errors / failed-request URLs matching one are ignored
    # (e.g. a known-harmless favicon 404).
    ignore_console: list[str] = Field(default_factory=list)
    ignore_requests: list[str] = Field(default_factory=list)
    # How long a click/fill/assertion waits for its element.
    timeout_ms: int = 5000
    # expect_text waits for an element's text to stop CHANGING for this long
    # before checking it -- a negative condition ("must not contain X") must
    # not pass just because a streaming AI answer hadn't typed X yet. The
    # 300ms default fits a typical demo app; a slower real production LLM
    # response can need more.
    settle_ms: int = 300
    # Opening a page is a different kind of wait (DNS, TLS, a cold server), so
    # it gets its own, longer limit -- and one retry by default, because a
    # single slow first connection shouldn't read as "the page is broken".
    # A retry is never silent: the result says the page needed a second try.
    navigation_timeout_ms: int = 15000
    navigation_retries: int = 1
    # Save a full-page PNG of every failed UI check/case under the run's
    # screenshots/ folder, and point to it from the report.
    screenshots: bool = True
    # Record a Playwright video / Playwright trace for every check/case, but
    # only ever KEEP (write to the run's videos/traces/ folder) the one for a
    # failing test -- a passing test's recording is discarded, same
    # discipline as the screenshot above. Both default off (unlike
    # screenshots): heavier than a PNG, and most runs don't need either.
    # With `repeat`, only the first failing run's is kept.
    video: bool = False
    trace: bool = False

    @model_validator(mode="after")
    def _valid(self) -> "UIConfig":
        import re

        for pattern in (*self.ignore_console, *self.ignore_requests):
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"{pattern!r} is not a valid regular expression: {exc}") from exc
        if not self.pages:
            raise ValueError("ui.pages must list at least one page path")
        for page in self.pages:
            if not page.startswith("/"):
                raise ValueError(f"ui.pages entries are paths starting with '/', got {page!r}")
        for page in self.anonymous_pages:
            if page not in self.pages:
                raise ValueError(f"ui.anonymous_pages entry {page!r} must also be listed in ui.pages")
        if len(set(self.devices)) != len(self.devices):
            raise ValueError("ui.devices lists the same device name more than once")
        if self.timeout_ms <= 0:
            raise ValueError("ui.timeout_ms must be positive")
        if self.settle_ms <= 0:
            raise ValueError("ui.settle_ms must be positive")
        if self.navigation_timeout_ms <= 0:
            raise ValueError("ui.navigation_timeout_ms must be positive")
        if not 0 <= self.navigation_retries <= 5:
            raise ValueError("ui.navigation_retries must be between 0 and 5")
        return self


class QAConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Optional so a UI-only project (no API spec) is possible; when a spec IS
    # given, validation_error_status is still required (checked below).
    spec: Optional[str] = None
    environments: dict[str, EnvironmentConfig]
    validation_error_status: Optional[int] = None
    ui: Optional[UIConfig] = None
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

    @model_validator(mode="after")
    def _at_least_one_environment(self) -> "QAConfig":
        if not self.environments:
            raise ValueError("at least one environment must be declared")
        return self

    @model_validator(mode="after")
    def _spec_needs_validation_status(self) -> "QAConfig":
        if self.spec is not None and self.validation_error_status is None:
            raise ValueError(
                "validation_error_status is required when `spec` is set "
                "(the status your API returns for a bad request, e.g. 400 or 422)"
            )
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


class ResourceDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    created_by: list[str]
    id: str  # JSONPath-like pointer into the create response, e.g. "$.code_id"
    cleanup: CleanupDef
    # G7 cross-tenant isolation (opt-in per resource).
    tenant_scoped: bool = False
    # How to read this resource back by id -- same {operation, path, query,
    # body} shape as `cleanup`, "{id}" substituted the same way. Required
    # when tenant_scoped is true (enforced in config/loader.py, where the
    # Contract Model is available to validate the operationId too).
    read: Optional[CleanupDef] = None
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
# ui_cases/*.yaml -- declared browser cases (steps run by Playwright)
# ---------------------------------------------------------------------------


class UICaseDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    page: str = "/"  # opened before the first step
    steps: list[dict[str, Any]]
    # Run the whole case this many times, each on a fresh page. AI products
    # don't always answer the same way twice, so a single pass proves little;
    # the case passes when at least `min_pass` runs pass (default: all).
    repeat: int = 1
    min_pass: Optional[int] = None
    # Runs with no saved session even when ui.login is configured -- for a
    # case that must exercise the logged-out view of a page in the same run
    # as every other, authenticated case. Ignored (a no-op) when ui.login is
    # not set.
    anonymous: bool = False
    source: Optional[str] = None

    @model_validator(mode="after")
    def _valid_steps_and_repeat(self) -> "UICaseDef":
        from ..ui.steps import normalize_step

        if not self.steps:
            raise ValueError("a UI case needs at least one step")
        normalized = []
        for index, raw in enumerate(self.steps):
            try:
                normalized.append(normalize_step(raw))
            except ValueError as exc:
                raise ValueError(f"steps[{index}]: {exc}") from exc
        self.steps = normalized
        if not self.page.startswith("/"):
            raise ValueError(f"page must be a path starting with '/', got {self.page!r}")
        if self.repeat < 1:
            raise ValueError("repeat must be at least 1")
        if self.min_pass is not None and not (1 <= self.min_pass <= self.repeat):
            raise ValueError(f"min_pass must be between 1 and repeat ({self.repeat})")
        return self

    @property
    def required_passes(self) -> int:
        return self.min_pass if self.min_pass is not None else self.repeat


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
