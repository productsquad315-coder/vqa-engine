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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from ..baseline import build_baseline
from ..baseline.qa_data import QAData
from ..config import ResourcesConfig
from ..contract import ContractModel
from ..rules.request_ops import set_at
from .bindings import extract_json_path
from .request_exec import execute, merge_body
from .transport import Response, Transport

_PLACEHOLDER_RE = re.compile(r"^<fixture:(.+)>$")


@dataclass
class LedgerEntry:
    operation_id: str
    resource_name: str
    resource_id: str
    created_at: datetime


@dataclass
class ResourceLedger:
    entries: list[LedgerEntry] = field(default_factory=list)

    def record(self, operation_id: str, resource_name: str, resource_id: str) -> None:
        self.entries.append(
            LedgerEntry(operation_id, resource_name, resource_id, datetime.now(timezone.utc))
        )

    def in_reverse_creation_order(self) -> list[LedgerEntry]:
        return list(reversed(self.entries))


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
    ):
        self.transport = transport
        self.contract = contract
        self.resources = resources
        self.qa_data = qa_data
        self.ledger = ledger
        self.headers = headers or {}

    # -- public API -----------------------------------------------------

    def build(self, fixture_name: str) -> FixtureBuildResult:
        return self._build(fixture_name, captured_this_build={})

    def resolve_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """Fills every "<fixture:name>" placeholder in a (non-fixture) test
        request by building each referenced fixture fresh."""
        resolved = request
        for field_path, fixture_name in _find_placeholders(request).items():
            result = self.build(fixture_name)
            resolved = set_at(resolved, field_path, result.resource_id)
        return resolved

    # -- internals --------------------------------------------------------

    def _build(self, fixture_name: str, captured_this_build: dict[str, str]) -> FixtureBuildResult:
        if fixture_name not in self.resources.fixtures:
            raise KeyError(f"Unknown fixture: {fixture_name!r}")

        steps = self.resources.fixtures[fixture_name]
        responses: list[Response] = []
        result_resource_id: Optional[str] = None
        result_resource_name: Optional[str] = None

        for step in steps:
            operation = self.contract.get(step.operation)
            baseline = build_baseline(operation, self.qa_data, self.resources)
            step_request = {
                "path": {**baseline.path, **step.path},
                "query": {**baseline.query, **step.query},
                "headers": dict(baseline.headers),
                "body": merge_body(baseline.body, step.body),
            }

            for field_path, ref_fixture_name in _find_placeholders(step_request).items():
                target_type = _fixture_resource_type(self.resources, ref_fixture_name)
                if target_type is not None and target_type in captured_this_build:
                    value = captured_this_build[target_type]
                else:
                    nested = self._build(ref_fixture_name, {})
                    value = nested.resource_id
                    responses.extend(nested.responses)
                step_request = set_at(step_request, field_path, value)

            response = execute(self.transport, operation, step_request, extra_headers=self.headers)
            responses.append(response)

            for resource_name, resource_def in self.resources.resources.items():
                if step.operation in resource_def.created_by and resource_name not in captured_this_build:
                    resource_id = extract_json_path(response.body, resource_def.id)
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
