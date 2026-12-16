"""Builds resource preconditions from resources.yaml's `fixtures` section.

A fixture is an ordered list of operation calls (e.g. `active_code:
[provisionCode, {operation: patchCode, body: {action: activate}}]`). Each
step's request is the step operation's own baseline (required fields
resolved the usual way), overridden by whatever `path`/`body`/`query` the
step itself declares. The FIRST step whose operation is a resource's
`created_by` captures that resource's id (via the resource's `id`
JSONPath-like pointer) -- that becomes the fixture's result.

A later step's own bound placeholder (e.g. patchCode's `path.code_id`,
bound to fixture "code") is resolved by REUSING the id already captured
earlier in this SAME sequence if this sequence already produced a resource
of that type (self-reference -- the whole point of `active_code` is to act
on the very widget/code step 1 just created). Only when this sequence has
not itself produced that resource type does the referenced fixture get
built independently, fresh, in its own right.

Every created resource is recorded in a ResourceLedger -- what cleanup.py /
the pytest plugin drains afterward.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from ..baseline import build_baseline
from ..baseline.qa_data import QAData
from ..config import ResourcesConfig
from ..contract import ContractModel
from ..rules.request_ops import set_at
from .bindings import BindingError, extract_json_path, resolve_value
from .ledger_journal import journal_event, new_ref
from .request_exec import execute, merge_body, with_cookies
from .transport import Response, Transport

_PLACEHOLDER_RE = re.compile(r"^<fixture:(.+)>$")

# Part 1 of the client-settable-id fix (plan/fixture_proposals.py explains
# when a resource gets `generated_id`): a reserved, obviously-out-of-range
# integer floor and a recognizable string prefix, so a generated test value
# is identifiable as Govi Testing Engine's own data even against a target that does not
# isolate test data from real records.
_GENERATED_ID_PREFIX = "vqa-test-"
_GENERATED_INT_FLOOR = 900_000_000_000


def generate_test_id_value(kind: str) -> Any:
    """A fresh, unique value for a resource's `generated_id` field.

    `kind` is "integer" or "uuid" (see config/models.GeneratedIdDef). Every
    call returns a new value -- callers that need the SAME value for a
    create and its later read/cleanup must generate it once and reuse it,
    exactly like a server-returned id is captured once per fixture build.
    """
    if kind == "integer":
        return _GENERATED_INT_FLOOR + secrets.randbelow(99_999_999_999)
    return f"{_GENERATED_ID_PREFIX}{secrets.token_hex(8)}"


def inject_generated_id(
    resources: ResourcesConfig, operation_id: str, request: dict[str, Any],
    exclude: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Part 1 of the client-settable-id fix, shared by every place in the
    engine that builds a request for an operation that might be a
    resource's `created_by` -- not just :class:`FixtureBuilder` (whose own
    ``_build`` calls this too): the standalone G1 happy-path test for a
    create operation, G8 idempotency, G9 partial-failure, G14 lifecycle,
    G16 async jobs, G17 rate-limit probes, and G19 transitions all execute a
    create request directly, without going through a NAMED fixture.

    For every resource whose `created_by` includes `operation_id` and which
    declares `generated_id`, fills that exact request-body field with a
    fresh, GOVI-chosen value -- UNLESS the field is already present (a
    reviewed fixture step, or a deliberate G6/G12 fault test, explicitly set
    it; Govi Testing Engine must never clobber a value the test intentionally provided), OR
    the body is not a JSON object at all (a deliberately wrong-typed body --
    a string, a list, `None` -- for a G6/G12 fault test has no field to set
    and must never be coerced into one).

    Returns ``(request, generated)`` where ``generated`` maps resource name
    -> the exact value injected, for the caller to use as that resource's id
    directly (bypassing a response read-back, which this whole fix exists to
    not depend on).
    """
    generated: dict[str, Any] = {}
    if not isinstance(request.get("body"), dict):
        return request, generated
    for resource_name, resource_def in resources.resources.items():
        if (
            operation_id not in resource_def.created_by
            or resource_def.generated_id is None
            or resource_name in exclude
        ):
            continue
        field_name = resource_def.generated_id.field
        if field_name in request["body"]:
            continue
        value = generate_test_id_value(resource_def.generated_id.kind)
        request = set_at(request, f"body.{field_name}", value)
        generated[resource_name] = value
    return request, generated


@dataclass
class LedgerEntry:
    operation_id: str
    resource_name: str
    resource_id: str
    created_at: datetime
    ref: str = ""


@dataclass
class ResourceLedger:
    entries: list[LedgerEntry] = field(default_factory=list)

    def record(self, operation_id: str, resource_name: str, resource_id: str) -> None:
        entry = LedgerEntry(operation_id, resource_name, resource_id, datetime.now(timezone.utc), new_ref())
        self.entries.append(entry)
        journal_event(
            "created", ref=entry.ref, operation_id=operation_id,
            resource_name=resource_name, resource_id=resource_id,
        )

    def record_unidentified(self, operation_id: str, resource_name: str, reason: str) -> None:
        """A create succeeded but its response exposed no cleanup id: journaled
        (the integrity gate fails on it) but not drainable."""
        journal_event(
            "created", ref=new_ref(), operation_id=operation_id,
            resource_name=resource_name, resource_id=None, reason=reason,
        )

    def in_reverse_creation_order(self) -> list[LedgerEntry]:
        return list(reversed(self.entries))

    def entries_for_ids(self, resource_ids: set[str]) -> list[LedgerEntry]:
        """Entries whose id (as text) is in ``resource_ids``, in creation order.

        Backed by an id index extended lazily as ``entries`` grows, so a lookup
        costs the number of candidates rather than the whole ledger. The index
        is rebuilt if ``entries`` was replaced or shrunk (e.g. after a drop)."""
        index = getattr(self, "_index", None)
        if index is None or self._indexed_list is not self.entries or self._indexed_len > len(self.entries):
            index = self._index = {}
            self._indexed_list = self.entries
            self._indexed_len = 0
        for position in range(self._indexed_len, len(self.entries)):
            index.setdefault(str(self.entries[position].resource_id), []).append(position)
        self._indexed_len = len(self.entries)
        positions = sorted({p for rid in resource_ids for p in index.get(rid, ())})
        return [self.entries[p] for p in positions]


@dataclass
class FixtureBuildResult:
    fixture_name: str
    resource_id: Optional[str]
    resource_name: Optional[str]
    responses: list[Response] = field(default_factory=list)


def _find_placeholders(request: dict[str, Any]) -> dict[str, str]:
    """field_path -> fixture_name for every "<fixture:...>" leaf in `request`."""
    found: dict[str, str] = {}

    def walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for key, val in node.items():
                walk(val, f"{prefix}.{key}" if prefix else key)
        elif isinstance(node, list):
            for i, val in enumerate(node):
                walk(val, f"{prefix}[{i}]")
        elif isinstance(node, str):
            m = _PLACEHOLDER_RE.match(node)
            if m:
                found[prefix] = m.group(1)

    for top_key, request_key in (("path", "path"), ("query", "query"), ("header", "headers")):
        walk(request.get(request_key, {}), top_key)
    walk(request.get("body"), "body")
    walk(request.get("cookies", {}), "cookie")
    return found


def _fixture_resource_type(resources: ResourcesConfig, fixture_name: str) -> Optional[str]:
    """Which resource (by name) does building this fixture ultimately produce?"""
    steps = resources.fixtures.get(fixture_name, [])
    for step in steps:
        for resource_name, resource_def in resources.resources.items():
            if step.operation in resource_def.created_by:
                return resource_name
    return None


class FixtureBuilder:
    def __init__(
        self,
        transport: Transport,
        contract: ContractModel,
        resources: ResourcesConfig,
        qa_data: QAData,
        ledger: ResourceLedger,
        headers: Optional[dict[str, str]] = None,
        run_id: Optional[str] = None,
    ):
        self.transport = transport
        self.contract = contract
        self.resources = resources
        self.qa_data = qa_data
        self.ledger = ledger
        self.headers = headers or {}
        self.run_id = run_id

    # -- public API -----------------------------------------------------

    def build(self, fixture_name: str) -> FixtureBuildResult:
        return self._build(fixture_name, captured_this_build={}, active=())

    def resolve_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """Fills every "<fixture:name>" placeholder in a (non-fixture) test
        request by building each referenced fixture fresh."""
        resolved = request
        for field_path, fixture_name in _find_placeholders(request).items():
            result = self.build(fixture_name)
            resolved = set_at(resolved, field_path, result.resource_id)
        return resolved

    # -- internals --------------------------------------------------------

    def _build(self, fixture_name: str, captured_this_build: dict[str, str], active: tuple[str, ...] = ()) -> FixtureBuildResult:
        if fixture_name in active:
            raise BindingError("fixture dependency cycle: " + " -> ".join((*active, fixture_name)))
        if fixture_name not in self.resources.fixtures:
            raise KeyError(f"Unknown fixture: {fixture_name!r}")
        active = (*active, fixture_name)

        steps = self.resources.fixtures[fixture_name]
        responses: list[Response] = []
        result_resource_id: Optional[str] = None
        result_resource_name: Optional[str] = None

        for step in steps:
            operation = self.contract.get(step.operation)
            baseline = build_baseline(operation, self.qa_data, self.resources)
            step_request = with_cookies({
                "path": {**baseline.path, **step.path},
                "query": {**baseline.query, **step.query},
                "headers": dict(baseline.headers),
                "body": merge_body(baseline.body, step.body),
            }, baseline)

            for field_path, ref_fixture_name in _find_placeholders(step_request).items():
                target_type = _fixture_resource_type(self.resources, ref_fixture_name)
                if target_type is not None and target_type in captured_this_build:
                    value = captured_this_build[target_type]
                else:
                    nested = self._build(ref_fixture_name, {}, active)
                    value = nested.resource_id
                    responses.extend(nested.responses)
                step_request = set_at(step_request, field_path, value)

            if self.run_id is not None:
                # qa-data `${run_id}` values reach a fixture's own request too,
                # not just the final test request.
                step_request = resolve_value(step_request, {"run_id": self.run_id})

            # Part 1 of the client-settable-id fix: this step creates a
            # resource whose id the CLIENT (not the server) sets. Generate a
            # fresh, obviously-test value for that exact request-body field
            # BEFORE sending the request, so Govi Testing Engine -- not an ambiguous response
            # read-back -- is the authority on what this resource's id is.
            step_request, generated_this_step = inject_generated_id(
                self.resources, step.operation, step_request, exclude=frozenset(captured_this_build),
            )

            response = execute(self.transport, operation, step_request, extra_headers=self.headers)
            responses.append(response)
            if not 200 <= response.status < 300:
                # A precondition that did not happen (a failed create, or a
                # failed activate/patch step) must not be silently built on:
                # the test would then run against the wrong state.
                raise BindingError(
                    f"fixture {fixture_name!r} step {step.operation!r} returned HTTP {response.status}"
                )

            for resource_name, resource_def in self.resources.resources.items():
                if step.operation in resource_def.created_by and resource_name not in captured_this_build:
                    if resource_name in generated_this_step:
                        # Govi Testing Engine chose this id itself; no need to (and no
                        # guarantee the response would) echo it back.
                        resource_id = generated_this_step[resource_name]
                    else:
                        try:
                            resource_id = extract_json_path(response.body, resource_def.id)
                        except BindingError as exc:
                            self.ledger.record_unidentified(step.operation, resource_name, str(exc))
                            raise
                    captured_this_build[resource_name] = resource_id
                    self.ledger.record(step.operation, resource_name, resource_id)
                    if result_resource_id is None:
                        result_resource_id = resource_id
                        result_resource_name = resource_name

        return FixtureBuildResult(
            fixture_name=fixture_name,
            resource_id=result_resource_id,
            resource_name=result_resource_name,
            responses=responses,
        )
