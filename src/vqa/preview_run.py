"""Pure safety analysis for a proposed Govi Testing Engine run.

This module deliberately knows nothing about the CLI, project files, or HTTP.
It accepts the small pieces of information a planner already has and produces a
serializable description a caller can show before it sends any request.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping


_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE", "TRACE"})


def _value(source: Any, name: str, default: Any = None) -> Any:
    """Read a named value from a mapping or a duck-typed planner object."""
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)


def _first(source: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        value = _value(source, name, None)
        if value is not None:
            return value
    return default


def _text(value: Any) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _as_items(value: Any) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, Mapping)):
        return (value,)
    try:
        return tuple(value)
    except TypeError:
        return (value,)


@dataclass(frozen=True)
class PreviewRequest:
    """One request or action shown to a user before a run starts."""

    check_id: str
    operation_id: str | None
    method: str | None
    path: str | None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PreviewResource:
    """A resource the declared plan says it may create."""

    name: str
    check_id: str
    operation_id: str | None
    via_method: str | None
    cleanup_declared: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PreviewRun:
    """Serializable, conservative safety summary of a planned run."""

    reads: tuple[PreviewRequest, ...]
    writes_by_method: dict[str, tuple[PreviewRequest, ...]]
    created_resources: tuple[PreviewResource, ...]
    cleanup_actions: tuple[PreviewRequest, ...]
    rate_limit_sensitive: tuple[PreviewRequest, ...]
    requires_write_approval: bool

    @property
    def write_count(self) -> int:
        return sum(len(items) for items in self.writes_by_method.values())

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-ready data with stable method ordering."""
        return {
            "reads": [item.to_dict() for item in self.reads],
            "writes_by_method": {
                method: [item.to_dict() for item in items]
                for method, items in self.writes_by_method.items()
            },
            "created_resources": [item.to_dict() for item in self.created_resources],
            "cleanup_actions": [item.to_dict() for item in self.cleanup_actions],
            "rate_limit_sensitive": [item.to_dict() for item in self.rate_limit_sensitive],
            "requires_write_approval": self.requires_write_approval,
            "counts": {
                "reads": len(self.reads),
                "writes": self.write_count,
                "created_resources": len(self.created_resources),
                "cleanup_actions": len(self.cleanup_actions),
                "rate_limit_sensitive": len(self.rate_limit_sensitive),
            },
        }


def _request(item: Any, check_id: str, *, fallback_operation: str | None = None) -> PreviewRequest:
    method = _text(_first(item, "method", "http_method"))
    if method:
        method = method.upper()
    return PreviewRequest(
        check_id=check_id,
        operation_id=_text(_first(item, "operation_id", "operation", default=fallback_operation)),
        method=method,
        path=_text(_first(item, "path", "path_template", "url")),
        reason=_text(_first(item, "reason", "description")),
    )


def _cleanup_requests(item: Any, check_id: str, operation_id: str | None) -> tuple[PreviewRequest, ...]:
    cleanup = _first(item, "cleanup", "cleanup_actions")
    requests: list[PreviewRequest] = []
    for action in _as_items(cleanup):
        if action is True:
            action = {}
        request = _request(action, check_id, fallback_operation=operation_id)
        # A cleanup definition may only name an operation.  It is still
        # valuable to disclose it instead of inventing a method/path.
        requests.append(request)
    return tuple(requests)


def _resource_names(item: Any, cleanup_exists: bool) -> tuple[str, ...]:
    explicit = _first(item, "created_resources", "creates", "created_resource", "resource")
    names: list[str] = []
    for value in _as_items(explicit):
        if isinstance(value, Mapping):
            value = _first(value, "name", "resource", "id")
        name = _text(value)
        if name:
            names.append(name)
    # A planner may intentionally use a boolean when it cannot name the
    # resource yet.  Preserve that safety signal without pretending to know
    # its identity.
    if not names and bool(_value(item, "creates_resource", False)):
        names.append("unnamed resource")
    if not names and cleanup_exists:
        inferred = _text(_first(item, "resource_name", "name"))
        if inferred:
            names.append(inferred)
    return tuple(dict.fromkeys(names))


def _rate_sensitive(item: Any) -> bool:
    if any(bool(_value(item, name, False)) for name in ("rate_limit_sensitive", "rate_limited")):
        return True
    category = _text(_first(item, "category", "rule", "kind"))
    if category and category.lower().replace("-", "_") == "rate_limit":
        return True
    tags = _as_items(_value(item, "tags", ()))
    return any(_text(tag) and _text(tag).lower().replace("-", "_") == "rate_limit" for tag in tags)


def analyze_preview_run(planned_checks: Iterable[Any]) -> PreviewRun:
    """Classify planned checks without executing or mutating anything.

    A check can be a mapping or an object.  It may represent one request, or
    contain a ``steps``/``requests`` collection.  Unknown methods are treated
    as writes: the preview must never accidentally make a potentially mutating
    request look safe.
    """
    reads: list[PreviewRequest] = []
    writes: dict[str, list[PreviewRequest]] = {}
    resources: list[PreviewResource] = []
    cleanup_actions: list[PreviewRequest] = []
    rate_sensitive: list[PreviewRequest] = []

    for index, check in enumerate(planned_checks, start=1):
        check_id = _text(_first(check, "check_id", "id", "name", "test_id")) or f"check-{index}"
        parent_operation = _text(_first(check, "operation_id", "operation"))
        parts = _first(check, "requests", "steps")
        request_parts = _as_items(parts) if parts is not None else (check,)
        workflow_cleanup = _cleanup_requests(check, check_id, parent_operation) if parts is not None else ()
        cleanup_actions.extend(workflow_cleanup)

        for part in request_parts:
            request = _request(part, check_id, fallback_operation=parent_operation)
            # Workflow-level metadata applies to individual steps unless a
            # step provides its own value.
            cleanup = _cleanup_requests(part, check_id, request.operation_id)
            if parts is None:
                cleanup_actions.extend(cleanup)

            method = request.method
            if method in _READ_METHODS:
                reads.append(request)
            else:
                writes.setdefault(method or "UNKNOWN", []).append(request)

            for name in _resource_names(part, bool(cleanup or workflow_cleanup)):
                resources.append(PreviewResource(
                    name=name,
                    check_id=check_id,
                    operation_id=request.operation_id,
                    via_method=method,
                    cleanup_declared=bool(cleanup),
                ))

            if _rate_sensitive(part) or (part is not check and _rate_sensitive(check)):
                rate_sensitive.append(request)

    return PreviewRun(
        reads=tuple(reads),
        writes_by_method={method: tuple(writes[method]) for method in sorted(writes)},
        created_resources=tuple(resources),
        cleanup_actions=tuple(cleanup_actions),
        rate_limit_sensitive=tuple(rate_sensitive),
        requires_write_approval=bool(writes),
    )

