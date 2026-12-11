"""The Contract Model: a flat, version-agnostic view of an OpenAPI spec.

Every other component in this engine reads only this model -- never the raw
spec dict, and never openapi-core's own spec objects directly (the one
sanctioned exception is the Validate stage's G4 contract check, which needs
openapi-core itself to unmarshal/validate responses; it reaches that through
``ContractModel.openapi``, not by re-parsing the spec).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Optional

# HTTP methods OpenAPI recognizes as operations under a path item.
HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")


@dataclass(frozen=True)
class Parameter:
    """One path/query/header/cookie parameter, with its plain JSON Schema."""

    name: str
    location: str  # "path" | "query" | "header" | "cookie"
    required: bool
    schema: dict[str, Any] = field(default_factory=dict)
    # OpenAPI 3 array serialization exactly as the spec declares it (None =
    # unstated, so the location's default applies). Swagger 2's
    # `collectionFormat` arrives here via the converter.
    style: Optional[str] = None
    explode: Optional[bool] = None
    # Swagger 2 has one query-array format (tsv) with no OpenAPI 3 style.
    # The converter preserves it in an extension and the loader carries that
    # exact wire intent here. None keeps native OpenAPI style/explode rules.
    collection_format: Optional[str] = None
    # Exact array delimiter (`x-vqa-delimiter`) for a Swagger collectionFormat
    # OpenAPI 3 cannot express (tsv, or ssv/pipes in a header). Beats style.
    delimiter: Optional[str] = None

    @property
    def serialization(self) -> tuple:
        """(style, explode, collection_format, delimiter) as the transport takes it."""
        return (self.style, self.explode, self.collection_format, self.delimiter)

    @property
    def field_path(self) -> str:
        """Dotted-path identity used by rules/results, e.g. ``path.code_id``."""
        return f"{self.location}.{self.name}"


@dataclass(frozen=True)
class ResponseSpec:
    """One declared response for an operation, keyed by status code."""

    status_code: str  # e.g. "200", "4XX", "default"
    content_type: Optional[str] = None
    schema: Optional[dict[str, Any]] = None
    links: tuple["LinkSpec", ...] = ()

    @property
    def has_body(self) -> bool:
        return self.schema is not None


@dataclass(frozen=True)
class LinkSpec:
    """A supported OpenAPI response link (operationId + body-derived parameters)."""
    name: str
    operation_id: str
    parameters: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Operation:
    """One operation (path + method) with everything a rule/baseline needs."""

    operation_id: str
    method: str
    path: str
    tags: tuple[str, ...] = ()
    parameters: tuple[Parameter, ...] = ()
    request_body_schema: Optional[dict[str, Any]] = None
    request_body_required: bool = False
    request_body_content_type: Optional[str] = None
    responses: dict[str, ResponseSpec] = field(default_factory=dict)
    # Header name(s) that carry this operation's credentials, resolved at
    # load time from the spec's `security` + `components.securitySchemes`
    # (G13, auth enforcement) -- empty when no security applies, the
    # requirement has multiple OR'd alternatives, or it uses a scheme type
    # this engine doesn't know how to manipulate on the wire (oauth2,
    # openIdConnect, an apiKey in query/cookie). See contract/loader.py's
    # `_resolve_auth_headers` for exactly which shapes resolve.
    auth_headers: tuple[str, ...] = ()
    # Per-field `encoding` of the chosen form/multipart request media type:
    # {field: {style, explode, collection_format, delimiter, contentType}}.
    request_body_encoding: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Semantics a Swagger 2 -> OpenAPI 3 conversion lost that this operation
    # REQUIRED (from `x-vqa-conversion.blocking`). Non-empty => do not execute.
    conversion_blocking: tuple[str, ...] = ()
    conversion_lost: tuple[str, ...] = ()

    @property
    def path_parameters(self) -> tuple[Parameter, ...]:
        return tuple(p for p in self.parameters if p.location == "path")

    @property
    def query_parameters(self) -> tuple[Parameter, ...]:
        return tuple(p for p in self.parameters if p.location == "query")

    @property
    def header_parameters(self) -> tuple[Parameter, ...]:
        return tuple(p for p in self.parameters if p.location == "header")

    @property
    def cookie_parameters(self) -> tuple[Parameter, ...]:
        return tuple(p for p in self.parameters if p.location == "cookie")

    @property
    def success_statuses(self) -> tuple[str, ...]:
        """Declared 2xx statuses, in ascending order."""
        out = []
        for code in self.responses:
            if code.isdigit() and code.startswith("2"):
                out.append(code)
        return tuple(sorted(out))


@dataclass(frozen=True)
class ContractModel:
    """The full, flat operations list for one spec, in spec document order."""

    spec_path: str
    operations: tuple[Operation, ...]
    openapi: Any = None  # the openapi_core.OpenAPI instance, for G4 use only

    def __post_init__(self) -> None:
        counts = Counter(op.operation_id for op in self.operations)
        dupes = {i for i, n in counts.items() if n > 1}
        if dupes:
            raise ValueError(f"Duplicate operationId(s) in spec: {sorted(dupes)}")

    @cached_property  # `get`/`has` are called per operation; rebuilding made planning quadratic
    def by_operation_id(self) -> dict[str, Operation]:
        return {op.operation_id: op for op in self.operations}

    def get(self, operation_id: str) -> Operation:
        try:
            return self.by_operation_id[operation_id]
        except KeyError as exc:
            raise KeyError(f"Unknown operationId: {operation_id!r}") from exc

    def has(self, operation_id: str) -> bool:
        return operation_id in self.by_operation_id


def operation_conversion_block_reason(operation: Operation) -> Optional[str]:
    """Why a converted operation must not run (its Swagger 2 -> OpenAPI 3
    conversion lost required semantics), or None. Plan assembly marks the
    operation's tests Blocked with this text."""
    if not operation.conversion_blocking:
        return None
    return "Swagger 2 conversion lost required semantics: " + "; ".join(operation.conversion_blocking)
