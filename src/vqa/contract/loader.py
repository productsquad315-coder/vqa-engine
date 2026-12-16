"""Loads an OpenAPI 3.0/3.1 spec into the flat, plain-Python Contract Model.

Wraps ``openapi-core`` for parsing/$ref-resolution/spec validation, but never
hands the raw openapi-core spec objects to callers outside this package --
everything is converted to plain dicts/lists/scalars before it leaves here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional, Union

from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

from jsonschema_path import SchemaPath
from openapi_core import Config, OpenAPI
from openapi_spec_validator.shortcuts import get_validator_cls
from openapi_spec_validator.validation.exceptions import ValidatorDetectError

from ..safe_input import SPEC_LIMITS, SafeInputError, load_document

from .model import HTTP_METHODS, ContractModel, LinkSpec, Operation, Parameter, ResponseSpec
from .swagger2 import is_swagger2


class SpecLoadError(Exception):
    """Raised when a spec file cannot be loaded or fails structural validation."""


# Per-load memo of already-expanded containers. A shared component schema is
# referenced by many operations and, in a large spec (Kubernetes, Stripe),
# re-expanding it each time through jsonschema_path dominates load time. Entries
# keep the source object so a recycled id() can never produce a false hit, and
# a result is only cached when no recursion cut happened inside it (a cut
# depends on which ancestors were being expanded).
_memo: dict[int, tuple[Any, Any]] = {}
_cuts = [0]


def _to_plain(node: Any, _active: Optional[set[int]] = None) -> Any:
    """Recursively resolve a jsonschema_path node into plain Python data.

    ``node.read_value()`` reveals a node's shape (dict/list/scalar) without
    resolving nested ``$ref``s; indexing into the node (``node[key]``) is what
    triggers ref resolution. So we use ``read_value()`` only to discover the
    keys/length, and recurse through indexing to actually dereference.

    A self-referential schema (a tree node, a Kubernetes JSONSchemaProps) would
    expand forever. A container already being expanded further up the stack is
    cut to ``{}`` ("any value"), which bounds the plain data while leaving
    every non-recursive constraint intact.
    """
    if hasattr(node, "read_value"):
        raw = node.read_value()
    else:
        raw = node

    if isinstance(raw, (dict, list)):
        hit = _memo.get(id(raw))
        if hit is not None and hit[0] is raw:
            return hit[1]
        active = _active if _active is not None else set()
        if id(raw) in active:
            _cuts[0] += 1
            return {}
        active.add(id(raw))
        cuts_before = _cuts[0]
        try:
            if isinstance(raw, dict):
                result: Any = {k: _to_plain(node[k], active) for k in raw.keys()}
            else:
                result = [_to_plain(node[i], active) for i in range(len(raw))]
        finally:
            active.discard(id(raw))
        if _cuts[0] == cuts_before:
            _memo[id(raw)] = (raw, result)
        return result
    return raw


MAX_OPERATIONS = 20_000
MAX_OPERATION_ID_LENGTH = 200
_BIDI_CONTROLS = set(chr(c) for c in (0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069))
_BRACED = re.compile(r"\{[^{}/]+\}")


class _RefGuardError(Exception):
    pass


def _short(text: str, limit: int = 220) -> str:
    line = (text.strip().splitlines() or [""])[0]
    return line if len(line) <= limit else line[:limit] + "..."


def _reason(exc: BaseException) -> str:
    """One sentence for a failure raised by the spec libraries. Their own
    messages often embed the whole offending document."""
    if isinstance(exc, RecursionError):
        return "a schema nests or loops through $ref too deeply to process"
    ref = getattr(exc, "ref", None)
    if ref is not None and type(exc).__name__ in ("PointerToNowhere", "Unresolvable", "Unretrievable", "NoSuchResource"):
        cause = exc.__cause__
        extra = f" ({_short(str(cause), 120)})" if isinstance(cause, _RefGuardError) else ""
        return (
            f"$ref {_short(str(ref), 120)!r} cannot be resolved{extra}; "
            "use #/components/... references, remote (http/https) references are never fetched, "
            "and file references must stay inside the spec's folder"
        )
    message = getattr(exc, "message", None) or str(exc)
    location = ""
    try:
        where = getattr(exc, "absolute_path", None)
        if where:
            location = " at " + "/".join(str(p) for p in where)
    except TypeError:
        pass
    message = str(message)
    # jsonschema messages begin with a repr() of the offending value, which for
    # a request body or parameter is a page of dict.
    cut = message.find(" is not ") if message[:1] in "{[" else -1
    if cut != -1:
        message = "value" + message[cut:]
    return _short(message) + location


def _require_inside(target: Path, root: Path) -> None:
    try:
        target.resolve().relative_to(root)
    except (ValueError, OSError) as exc:
        raise _RefGuardError("file references must stay inside the spec's folder") from exc


class _GuardedRefs(dict):
    """Reference handlers for every URI scheme: only ``file`` references that
    stay inside the spec's folder are read; anything else is refused instead of
    fetched (the stock handlers open http:// and file:///any/path)."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root.resolve()

    def __contains__(self, key: object) -> bool:
        return True

    def __getitem__(self, key: str):  # type: ignore[override]
        return self._read

    def get(self, key, default=None):  # type: ignore[override]
        return self._read

    def _read(self, uri: str) -> Any:
        parts = urlsplit(uri)
        if parts.scheme != "file":
            raise _RefGuardError(f"{parts.scheme or 'unknown'} references are never fetched")
        target = Path(url2pathname(unquote(parts.path)))
        _require_inside(target, self.root)
        return load_document(target, SPEC_LIMITS, label=f"Referenced file {target.name}", json_normalize=True)


def _scan_refs(raw: Any, root: Path, label: str) -> None:
    """Reject remote and out-of-folder $refs up front, naming where they are."""
    stack: list[tuple[Any, str]] = [(raw, "")]
    while stack:
        node, pointer = stack.pop()
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and not ref.startswith("#"):
                parts = urlsplit(ref)
                problem = None
                if parts.scheme and len(parts.scheme) > 1 and parts.scheme != "file":
                    problem = f"{parts.scheme} references are never fetched"
                else:
                    try:
                        if parts.scheme == "file":
                            candidate = Path(url2pathname(unquote(parts.path)))
                        else:
                            candidate = root / unquote(ref.split("#", 1)[0])
                        _require_inside(candidate, root)
                    except _RefGuardError as exc:
                        problem = str(exc)
                if problem:
                    raise SpecLoadError(f"{label}: $ref {_short(ref, 120)!r} at {pointer or '/'}: {problem}")
            for key, value in node.items():
                if isinstance(value, (dict, list)):
                    stack.append((value, f"{pointer}/{key}"))
        elif isinstance(node, list):
            for index, value in enumerate(node):
                if isinstance(value, (dict, list)):
                    stack.append((value, f"{pointer}/{index}"))


def _bad_operation_id(op_id: str) -> str:
    if not op_id.strip():
        return "is empty"
    if len(op_id) > MAX_OPERATION_ID_LENGTH:
        return f"is longer than {MAX_OPERATION_ID_LENGTH} characters"
    if op_id != op_id.strip() or op_id.endswith("."):
        return "starts or ends with whitespace or ends with a dot"
    if any(ord(c) < 32 or ord(c) == 127 or c in _BIDI_CONTROLS for c in op_id):
        return "contains control or bidirectional-override characters"
    if "/" in op_id or chr(92) in op_id:
        return "contains a path separator"
    return ""


def _check_structure(raw: dict[str, Any], label: str) -> None:
    """Problems that would otherwise surface as a library traceback, or as a
    test ID / file name that is unsafe to use."""
    paths = raw.get("paths")
    if not isinstance(paths, dict):
        return
    operations = 0
    seen_ids: dict[str, str] = {}
    for template, item in paths.items():
        stripped = _BRACED.sub("", str(template))
        if "{" in stripped or "}" in stripped:
            raise SpecLoadError(f"{label}: path {_short(str(template), 80)!r} has an unmatched or empty brace in its template")
        if not isinstance(item, dict):
            continue
        for method, op in item.items():
            if method not in HTTP_METHODS or not isinstance(op, dict):
                continue
            operations += 1
            if operations > MAX_OPERATIONS:
                raise SpecLoadError(f"{label}: more than {MAX_OPERATIONS:,} operations; split the spec")
            op_id = op.get("operationId")
            if not isinstance(op_id, str):
                continue  # missing/wrong type is reported by the structural validator
            bad = _bad_operation_id(op_id)
            if bad:
                raise SpecLoadError(
                    f"{label}: operationId {_short(op_id, 60)!r} ({method.upper()} {_short(str(template), 60)}) {bad}; "
                    "operationIds become test IDs and artifact names, so rename it in the spec"
                )
            folded = op_id.casefold()
            if folded in seen_ids and seen_ids[folded] != op_id:
                raise SpecLoadError(
                    f"{label}: operationIds {seen_ids[folded]!r} and {op_id!r} differ only by letter case; "
                    "test IDs and artifact files would collide on case-insensitive disks, so rename one"
                )
            seen_ids.setdefault(folded, op_id)


def load_spec(spec_path: Union[str, Path]) -> OpenAPI:
    """Load and structurally validate a local OpenAPI spec file.

    Limits and rules (file-level ones live in safe_input.py): at most
    ``MAX_OPERATIONS`` operations; remote ``$ref``s are never fetched and file
    ``$ref``s must stay inside the spec's folder; operationIds must be safe to
    use as test IDs."""
    path = Path(spec_path)
    if path.is_dir():
        raise SpecLoadError(f"Spec path {path} is a folder; point `spec:` at the OpenAPI file itself")
    if not path.is_file():
        raise SpecLoadError(f"Spec file not found: {path}")
    label = f"Spec {path}"
    try:
        raw_document = load_document(path, SPEC_LIMITS, label=label, json_normalize=True)
    except SafeInputError as exc:
        raise SpecLoadError(str(exc)) from exc
    if not isinstance(raw_document, dict):
        kind = "empty" if raw_document is None else f"a {type(raw_document).__name__}"
        raise SpecLoadError(f"{label} must be a JSON/YAML object with an `openapi` version field, but it is {kind}")
    if is_swagger2(raw_document):
        raise SpecLoadError(
            f"Swagger 2.0 spec detected at {path}. Govi Testing Engine keeps the original unchanged; "
            f"create a reviewable OpenAPI 3 draft with `qa import-spec {path}` and point qa.yaml at that draft."
        )
    if "openapi" not in raw_document:
        raise SpecLoadError(f"{label} has no top-level `openapi` version field (for example `openapi: 3.0.3`)")
    root = path.absolute().parent
    _scan_refs(raw_document, root.resolve(), label)
    _check_structure(raw_document, label)
    handlers = _GuardedRefs(root)
    try:
        base_cls = get_validator_cls(raw_document)
        validator_cls = type(base_cls.__name__, (base_cls,), {"resolver_handlers": handlers})
        schema_path = SchemaPath.from_dict(raw_document, base_uri=path.absolute().as_uri(), handlers=handlers)
        return OpenAPI(schema_path, config=Config(spec_validator_cls=validator_cls))
    except ValidatorDetectError as exc:
        raise SpecLoadError(f"{label} has an unsupported `openapi` version {_short(str(raw_document.get('openapi')), 40)!r}") from exc
    except Exception as exc:  # openapi-core raises several distinct types
        raise SpecLoadError(f"Failed to load/validate {label}: {_reason(exc)}") from exc


def _with_documented_example(schema: Any, holder: dict[str, Any]) -> Any:
    """OpenAPI 3 puts `example`/`examples` beside the schema (on the parameter
    or media-type object), not inside it. Every consumer here (baseline
    value precedence, G10 replay) reads the schema, so fold the sibling in
    unless the schema already carries its own."""
    if not isinstance(schema, dict) or "example" in schema or "examples" in schema:
        return schema
    for key in ("example", "examples"):
        if holder.get(key) not in (None, {}, []):
            return {**schema, key: holder[key]}
    return schema


def _parameter_from(node: Any) -> Parameter:
    plain = _to_plain(node)
    return Parameter(
        name=plain["name"],
        location=plain["in"],
        required=bool(plain.get("required", False)),
        schema=_with_documented_example(plain.get("schema") or {}, plain),
        style=plain.get("style"),
        explode=plain.get("explode"),
        collection_format=plain.get("x-vqa-collection-format"),
        delimiter=plain.get("x-vqa-delimiter"),
    )


def _merge_parameters(
    path_level: list[Any], op_level: list[Any]
) -> tuple[Parameter, ...]:
    """Operation-level parameters override path-level ones of the same (name, in)."""
    merged: dict[tuple[str, str], Parameter] = {}
    for node in path_level:
        p = _parameter_from(node)
        merged[(p.name, p.location)] = p
    for node in op_level:
        p = _parameter_from(node)
        merged[(p.name, p.location)] = p
    return tuple(merged.values())


def _request_body_from(node: Any) -> tuple[Any, bool, Any, dict[str, dict[str, Any]]]:
    if node is None:
        return None, False, None, {}
    plain = _to_plain(node)
    required = bool(plain.get("required", False))
    content = plain.get("content") or {}
    # Prefer application/json; otherwise take the first declared content type.
    content_type = "application/json" if "application/json" in content else None
    if content_type is None and content:
        content_type = next(iter(content))
    schema = None
    encoding: dict[str, dict[str, Any]] = {}
    if content_type is not None:
        media = content.get(content_type) or {}
        schema = _with_documented_example(media.get("schema"), media)
        for name, entry in (media.get("encoding") or {}).items():
            if isinstance(entry, dict):
                encoding[name] = {
                    "style": entry.get("style"),
                    "explode": entry.get("explode"),
                    "collection_format": entry.get("x-vqa-collection-format"),
                    "delimiter": entry.get("x-vqa-delimiter"),
                    "contentType": entry.get("contentType"),
                }
    return schema, required, content_type, encoding


def _responses_from(node: Any) -> dict[str, ResponseSpec]:
    plain = _to_plain(node)
    out: dict[str, ResponseSpec] = {}
    for status_code, resp in plain.items():
        content = (resp or {}).get("content") or {}
        content_type = "application/json" if "application/json" in content else None
        if content_type is None and content:
            content_type = next(iter(content))
        media = (content.get(content_type) or {}) if content_type else {}
        schema = _with_documented_example(media.get("schema"), media) if content_type else None
        links = tuple(
            LinkSpec(name=name, operation_id=link["operationId"], parameters=link.get("parameters") or {})
            for name, link in ((resp or {}).get("links") or {}).items()
            if isinstance(link, dict) and isinstance(link.get("operationId"), str)
        )
        out[str(status_code)] = ResponseSpec(status_code=str(status_code), content_type=content_type, schema=schema, links=links)
    return out


_SUPPORTED_SCHEME_HEADER = {
    # (type, scheme-or-None) -> the header this engine can remove/corrupt on
    # the wire. Anything not listed here (oauth2, openIdConnect, an apiKey in
    # query/cookie) resolves to no auth_headers for that operation -- see
    # `_resolve_auth_headers`.
    ("http", "bearer"): "Authorization",
    ("http", "basic"): "Authorization",
}


def _resolve_auth_headers(
    op_security: Optional[list[dict[str, list[str]]]],
    global_security: list[dict[str, list[str]]],
    security_schemes: dict[str, dict[str, Any]],
) -> tuple[str, ...]:
    """G13's auth-header resolution. `op_security=None` means the operation
    has no `security` key of its own and inherits the spec's global default;
    an explicit `[]` (empty list) on either means "no auth required" per the
    OpenAPI spec, which correctly resolves to no auth_headers here too.

    Deliberately narrow: more than one requirement in the effective list
    means OR'd alternatives (satisfying any one is enough), and removing
    only one alternative's credentials wouldn't reliably prove anything --
    skipped rather than guessed at. A requirement needing a scheme type this
    engine can't manipulate on the wire skips the whole operation for the
    same reason: a half-correct probe would manufacture false findings."""
    effective = op_security if op_security is not None else global_security
    if len(effective) != 1:
        return ()
    requirement = effective[0]
    if not requirement:
        return ()  # an explicit {} inside the list also means "optional" -- no required auth
    headers: list[str] = []
    for scheme_name in requirement:
        scheme = security_schemes.get(scheme_name) or {}
        stype = scheme.get("type")
        if stype == "apiKey" and scheme.get("in") == "header" and scheme.get("name"):
            headers.append(scheme["name"])
            continue
        # RFC 7235 auth schemes are case-insensitive; specs write "Bearer".
        header = _SUPPORTED_SCHEME_HEADER.get((stype, str(scheme.get("scheme", "")).lower()))
        if header is None:
            return ()
        headers.append(header)
    seen: dict[str, None] = {}
    for h in headers:
        seen.setdefault(h, None)
    return tuple(seen)


def build_contract_model(openapi: OpenAPI, spec_path: str) -> ContractModel:
    """Walk the loaded spec (in document order) into a flat ContractModel."""
    _memo.clear()
    try:
        return _build_contract_model(openapi, spec_path)
    finally:
        _memo.clear()


def _build_contract_model(openapi: OpenAPI, spec_path: str) -> ContractModel:
    spec = openapi.spec
    paths_node = spec["paths"]
    path_keys = list(paths_node.read_value().keys())

    spec_plain_keys = list(spec.read_value().keys())
    global_security = _to_plain(spec["security"]) if "security" in spec_plain_keys else []
    security_schemes: dict[str, dict[str, Any]] = {}
    if "components" in spec_plain_keys:
        components_keys = list(spec["components"].read_value().keys())
        if "securitySchemes" in components_keys:
            security_schemes = _to_plain(spec["components"]["securitySchemes"])

    operations: list[Operation] = []
    for path in path_keys:
        path_item = paths_node[path]
        path_item_plain_keys = list(path_item.read_value().keys())
        path_level_params = []
        if "parameters" in path_item_plain_keys:
            path_level_params = list(path_item["parameters"])

        for method in path_item_plain_keys:
            if method not in HTTP_METHODS:
                continue  # e.g. "parameters", "$ref", "summary" -- not an operation
            op_node = path_item[method]
            op_plain_keys = list(op_node.read_value().keys())

            operation_id = op_node["operationId"] if "operationId" in op_plain_keys else None
            if not operation_id:
                raise SpecLoadError(
                    f"Operation {method.upper()} {path} has no operationId; "
                    "every operation must declare one."
                )

            op_level_params = (
                list(op_node["parameters"]) if "parameters" in op_plain_keys else []
            )
            parameters = _merge_parameters(path_level_params, op_level_params)

            request_body_node = op_node["requestBody"] if "requestBody" in op_plain_keys else None
            body_schema, body_required, body_content_type, body_encoding = _request_body_from(request_body_node)

            responses = _responses_from(op_node["responses"])

            tags = tuple(_to_plain(op_node["tags"])) if "tags" in op_plain_keys else ()

            op_security = _to_plain(op_node["security"]) if "security" in op_plain_keys else None
            auth_headers = _resolve_auth_headers(op_security, global_security, security_schemes)

            conversion = _to_plain(op_node["x-vqa-conversion"]) if "x-vqa-conversion" in op_plain_keys else {}
            conversion = conversion if isinstance(conversion, dict) else {}

            operations.append(
                Operation(
                    operation_id=operation_id,
                    method=method.upper(),
                    path=path,
                    tags=tags,
                    parameters=parameters,
                    request_body_schema=body_schema,
                    request_body_required=body_required,
                    request_body_content_type=body_content_type,
                    responses=responses,
                    auth_headers=auth_headers,
                    request_body_encoding=body_encoding,
                    conversion_blocking=tuple(str(item) for item in conversion.get("blocking") or ()),
                    conversion_lost=tuple(str(item) for item in conversion.get("lost") or ()),
                )
            )

    return ContractModel(spec_path=spec_path, operations=tuple(operations), openapi=openapi)


def load_contract(spec_path: Union[str, Path]) -> ContractModel:
    """Load a spec file straight into a ContractModel."""
    openapi = load_spec(spec_path)
    try:
        return build_contract_model(openapi, str(spec_path))
    except SpecLoadError:
        raise
    except Exception as exc:
        raise SpecLoadError(f"Failed to read operations from spec {spec_path}: {_reason(exc)}") from exc
