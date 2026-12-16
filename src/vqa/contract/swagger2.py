"""Conservative Swagger 2.0 to OpenAPI 3.0 conversion.

The converter deliberately writes a reviewable OpenAPI 3 draft instead of
silently changing a team's original contract. It covers the Swagger 2.0
shapes Govi Testing Engine can execute safely: definitions, parameters, JSON/form bodies,
responses, server addresses, and common security schemes.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


class Swagger2ConversionError(ValueError):
    """The source document is not a usable Swagger 2.0 contract."""


class _UnsupportedSerialization(Swagger2ConversionError):
    """A parameter whose collectionFormat has no wire form Govi Testing Engine can send. Fatal
    for the strict converter; a per-operation `blocking`/`lost` entry in the
    report-producing one."""


def is_swagger2(document: Any) -> bool:
    return isinstance(document, dict) and str(document.get("swagger", "")) == "2.0"


_REF_REWRITES = {
    "#/definitions/": "#/components/schemas/",
    "#/parameters/": "#/components/parameters/",
    "#/responses/": "#/components/responses/",
    "#/securityDefinitions/": "#/components/securitySchemes/",
}


def _rewrite_refs(value: Any) -> Any:
    if isinstance(value, list):
        return [_rewrite_refs(item) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, item in value.items():
        if key == "$ref" and isinstance(item, str):
            for old, new in _REF_REWRITES.items():
                if item.startswith(old):
                    item = new + item[len(old):]
                    break
        out[key] = _rewrite_refs(item)
    return out


def _translate_nullable(value: Any) -> Any:
    """Swagger 2.0 has no `nullable`; Springfox, NSwag and swagger-codegen emit
    the `x-nullable` extension instead. Left untranslated, a field that
    legitimately returns null fails response validation and is sent null as
    a "must be rejected" probe. OpenAPI 3.0 only honours `nullable` next to
    a `type` (siblings of `$ref` are ignored), so that is the only shape
    translated; anything else keeps its extension untouched."""
    if isinstance(value, list):
        return [_translate_nullable(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {key: _translate_nullable(item) for key, item in value.items()}
    if out.get("x-nullable") is True and isinstance(out.get("type"), str):
        del out["x-nullable"]
        out["nullable"] = True
    return out


_SCHEMA_KEYS = {
    "$ref", "type", "format", "items", "default", "enum", "multipleOf",
    "maximum", "exclusiveMaximum", "minimum", "exclusiveMinimum", "maxLength",
    "minLength", "pattern", "maxItems", "minItems", "uniqueItems",
    "maxProperties", "minProperties", "additionalProperties", "properties",
    "required", "allOf", "oneOf", "anyOf", "not", "description", "title",
    "example", "readOnly", "xml", "discriminator", "nullable",
}


# ---------------------------------------------------------------------------
# Conversion-loss report
# ---------------------------------------------------------------------------

_KINDS = ("blocking", "lost", "approximated")


@dataclass(frozen=True)
class ConversionEntry:
    """One semantic the Swagger 2 -> OpenAPI 3 conversion changed.

    kind: ``lost`` (dropped), ``approximated`` (kept in a different shape) or
    ``blocking`` (REQUIRED semantics lost: the operation must not be executed).
    ``operation`` is "METHOD /path", or None for document-level entries."""

    kind: str
    operation: Optional[str]
    location: str
    message: str

    def text(self) -> str:
        return f"{self.location}: {self.message}"

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "operation": self.operation, "location": self.location, "message": self.message}


@dataclass
class ConversionReport:
    entries: list[ConversionEntry] = field(default_factory=list)
    operations: list[str] = field(default_factory=list)  # every converted "METHOD /path", in order

    def for_operation(self, operation: str, kind: Optional[str] = None) -> list[ConversionEntry]:
        return [e for e in self.entries if e.operation == operation and (kind is None or e.kind == kind)]

    @property
    def document_entries(self) -> list[ConversionEntry]:
        return [e for e in self.entries if e.operation is None]

    @property
    def blocked_operations(self) -> list[str]:
        return [op for op in self.operations if self.for_operation(op, "blocking")]

    @property
    def has_blocking(self) -> bool:
        return any(e.kind == "blocking" for e in self.entries)

    def to_dict(self) -> dict[str, Any]:
        def grouped(entries: list[ConversionEntry]) -> dict[str, list[dict[str, str]]]:
            return {
                kind: [{"location": e.location, "message": e.message} for e in entries if e.kind == kind]
                for kind in _KINDS
            }

        return {
            "format": "vqa-swagger2-conversion-report/1",
            "summary": {
                **{kind: sum(1 for e in self.entries if e.kind == kind) for kind in _KINDS},
                "operations": len(self.operations),
                "blocked_operations": len(self.blocked_operations),
            },
            "document": grouped(self.document_entries),
            "operations": {op: grouped(self.for_operation(op)) for op in self.operations},
        }


_report_var: ContextVar[Optional[ConversionReport]] = ContextVar("vqa_swagger2_report", default=None)
_operation_var: ContextVar[Optional[str]] = ContextVar("vqa_swagger2_operation", default=None)


def _note(kind: str, location: str, message: str) -> None:
    report = _report_var.get()
    if report is not None:
        entry = ConversionEntry(kind, _operation_var.get(), location, message)
        if entry not in report.entries:
            report.entries.append(entry)


def _reporting() -> bool:
    return _report_var.get() is not None


def write_conversion_report(report: ConversionReport, path: Any) -> None:
    """Write the machine-readable report (the `<spec>.conversion-report.json` sidecar)."""
    Path(path).write_text(json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def format_conversion_report(report: ConversionReport) -> str:
    """Human summary: counts, then every blocking and lost entry by operation."""
    data = report.to_dict()["summary"]
    lines = [
        f"Swagger 2 conversion: {data['operations']} operation(s); {data['blocking']} blocking, "
        f"{data['lost']} lost, {data['approximated']} approximated.",
    ]
    for entry in report.entries:
        if entry.kind == "approximated":
            continue
        scope = entry.operation or "document"
        lines.append(f"  [{entry.kind.upper()}] {scope} -> {entry.text()}")
    if report.blocked_operations:
        lines.append(
            f"{len(report.blocked_operations)} operation(s) are marked blocked and will not be executed: "
            + ", ".join(report.blocked_operations)
        )
    return "\n".join(lines)


_HANDLED_DOCUMENT_KEYS = {
    "swagger", "info", "host", "basePath", "schemes", "consumes", "produces", "paths", "definitions",
    "parameters", "responses", "securityDefinitions", "security", "tags", "externalDocs",
}
_HANDLED_OPERATION_KEYS = {
    "tags", "summary", "description", "externalDocs", "operationId", "deprecated", "security",
    "parameters", "responses", "consumes", "produces",
}
_HANDLED_PARAMETER_KEYS = (
    _SCHEMA_KEYS | {"name", "in", "description", "required", "deprecated", "allowEmptyValue", "collectionFormat",
                    "x-example", "x-nullable", "schema"}
)
_HANDLED_RESPONSE_KEYS = {"description", "schema", "examples", "headers", "$ref"}


def _note_unhandled(node: dict[str, Any], handled: set[str], location: str) -> None:
    for key in node:
        if key not in handled:
            what = "extension" if str(key).startswith("x-") else "keyword"
            _note("lost", f"{location}.{key}", f"{what} {key!r} has no OpenAPI 3 equivalent here and was dropped")


def _scan_schema_losses(value: Any, location: str) -> None:
    """x-nullable beside a $ref is ignored by OpenAPI 3 (siblings of $ref are
    dropped), so the nullability it declared is lost."""
    if isinstance(value, list):
        for index, item in enumerate(value):
            _scan_schema_losses(item, f"{location}[{index}]")
    elif isinstance(value, dict):
        if value.get("x-nullable") is True and "$ref" in value:
            _note("lost", location, "x-nullable beside a $ref cannot be expressed in OpenAPI 3.0; nullability is lost")
        for key, item in value.items():
            _scan_schema_losses(item, f"{location}.{key}")


def _normalize_discriminators(value: Any, location: str) -> Any:
    """Report mode only: a Swagger string discriminator becomes
    `{propertyName}`. Swagger infers the mapping from definition names; the
    converter does not synthesize one, so that is an approximation."""
    if isinstance(value, list):
        return [_normalize_discriminators(item, f"{location}[{i}]") for i, item in enumerate(value)]
    if not isinstance(value, dict):
        return value
    out = {key: _normalize_discriminators(item, f"{location}.{key}") for key, item in value.items()}
    if isinstance(out.get("discriminator"), str):
        _note("approximated", location, "string discriminator became {propertyName}; the implicit "
              "definition-name mapping Swagger 2 assumes is not written out")
        out["discriminator"] = {"propertyName": out["discriminator"]}
    return out


def _normalize_schema_files(value: Any, location: str) -> Any:
    """Report mode only: `type: file` is valid in Swagger 2 for a response or a
    formData parameter, never inside a reusable definition. Rather than abort
    the whole document, treat it as an opaque binary string and say so."""
    if isinstance(value, list):
        return [_normalize_schema_files(item, f"{location}[{i}]") for i, item in enumerate(value)]
    if not isinstance(value, dict):
        return value
    out = {key: _normalize_schema_files(item, f"{location}.{key}") for key, item in value.items()}
    if out.get("type") == "file":
        _note("approximated", location, "`type: file` inside a definition is not valid Swagger 2; "
              "treated as a binary string")
        out = {**{k: v for k, v in out.items() if k != "type"}, "type": "string", "format": "binary"}
    return out


def _parameter_schema(parameter: dict[str, Any]) -> dict[str, Any]:
    """Move Swagger's non-body parameter fields into an OpenAPI 3 schema."""
    # Swagger's parameter-level `required: true` belongs on the OpenAPI 3
    # Parameter object. Schema `required` is an array of object-property
    # names, so copying the boolean here produces an invalid contract.
    schema = {
        key: deepcopy(value)
        for key, value in parameter.items()
        if key in _SCHEMA_KEYS and key != "required"
    }
    # Swagger 2 has no parameter example; swagger-ui/codegen read `x-example`.
    if "x-example" in parameter and "example" not in schema:
        schema["example"] = deepcopy(parameter["x-example"])
    if schema.get("type") == "file":
        schema["type"] = "string"
        schema["format"] = "binary"
        _note("approximated", f"parameter {parameter.get('name')}", "type: file became a binary string")
    return schema


def _media_types(values: Any, fallback: str = "application/json") -> list[str]:
    if values is not None:
        if not isinstance(values, list) or any(not isinstance(item, str) or not item for item in values):
            raise Swagger2ConversionError("consumes/produces/schemes must be lists of nonempty strings.")
        if values:
            return values
    return [fallback]


def _collection_serialization(parameter: dict[str, Any], context: str) -> dict[str, Any]:
    location = parameter.get("in")
    fmt = parameter.get("collectionFormat")
    if fmt is None and parameter.get("type") != "array":
        return {}
    if parameter.get("type") != "array":
        raise Swagger2ConversionError(f"{context}: collectionFormat requires an array parameter.")
    if not isinstance(parameter.get("items"), dict) or not parameter["items"]:
        raise Swagger2ConversionError(f"{context}: array parameter needs items.")
    fmt = fmt or "csv"
    mapping = {
        ("query", "csv"): ("form", False),
        ("query", "multi"): ("form", True),
        ("query", "ssv"): ("spaceDelimited", False),
        ("query", "pipes"): ("pipeDelimited", False),
        ("path", "csv"): ("simple", False),
        ("header", "csv"): ("simple", False),
        ("formData", "csv"): ("form", False),
        ("formData", "multi"): ("form", True),
        ("formData", "ssv"): ("spaceDelimited", False),
        ("formData", "pipes"): ("pipeDelimited", False),
    }
    # OpenAPI 3 has no tab-delimited style, and no space/pipe style outside
    # query/form bodies. Keep the converted document valid (`simple`/`form`,
    # no explode) while preserving Swagger's exact wire contract in namespaced
    # extensions that Govi Testing Engine's loader and transport honour. A pair the transport
    # cannot send (`multi` in a path or header) is rejected by name.
    delimiters = {"tsv": "	", "ssv": " ", "pipes": "|"}
    if fmt in delimiters and (location, fmt) not in mapping:
        if location in {"query", "formData"}:
            style = "form"
        elif location in {"path", "header"}:
            style = "simple"
        else:
            style = None
        if style is not None:
            return {
                "style": style,
                "explode": False,
                "x-vqa-collection-format": fmt,
                "x-vqa-delimiter": delimiters[fmt],
            }
    if (location, fmt) not in mapping:
        raise _UnsupportedSerialization(
            f"{context}: collectionFormat {fmt!r} in {location!r} has no safe OpenAPI 3.0 serialization."
        )
    style, explode = mapping[(location, fmt)]
    return {"style": style, "explode": explode}


def _convert_parameter(parameter: dict[str, Any], context: str, serialize: bool = True) -> dict[str, Any]:
    location = parameter.get("in")
    if location not in {"query", "path", "header", "cookie"}:
        raise Swagger2ConversionError(f"{context}: unsupported parameter location {location!r}.")
    if not isinstance(parameter.get("name"), str) or not parameter["name"]:
        raise Swagger2ConversionError(f"{context}: parameter needs a name.")
    if parameter.get("type") == "file":
        raise Swagger2ConversionError(f"{context}: file parameters must use formData.")
    if location == "path" and parameter.get("required") is not True:
        raise Swagger2ConversionError(f"{context}: path parameters must be required.")
    converted = {
        key: deepcopy(value)
        for key, value in parameter.items()
        if key in {"name", "in", "description", "required", "deprecated", "allowEmptyValue"}
    }
    converted["schema"] = _parameter_schema(parameter)
    if not converted["schema"]:
        raise Swagger2ConversionError(f"{context}: parameter needs a Swagger type or schema.")
    if serialize:
        converted.update(_collection_serialization(parameter, context))
    if _reporting():
        _note_unhandled(parameter, _HANDLED_PARAMETER_KEYS, f"parameter {parameter['in']}.{parameter['name']}")
    return converted


def _convert_response(response: dict[str, Any], produces: Any) -> dict[str, Any]:
    if "$ref" in response:
        if set(response) != {"$ref"} or not isinstance(response["$ref"], str):
            raise Swagger2ConversionError("Response $ref must be the only response field.")
        if not response["$ref"].startswith("#/components/responses/"):
            raise Swagger2ConversionError(f"Unsupported response reference {response['$ref']!r}.")
        return {"$ref": response["$ref"]}
    converted: dict[str, Any] = {"description": response.get("description") or "Response."}
    if _reporting():
        _note_unhandled(response, _HANDLED_RESPONSE_KEYS, "response")
        usable = set(_media_types(produces))
        for mime in (response.get("examples") if isinstance(response.get("examples"), dict) else {}):
            if mime not in usable:
                _note("lost", f"response.examples.{mime}", "example for a media type the operation does not "
                      "produce has no OpenAPI 3 content entry")
        if len(usable) > 1:
            _note("approximated", "response.content", "multiple produces types became content entries with the "
                  "same schema; Swagger 2 gives no per-type schema")
    schema = response.get("schema")
    if schema is not None:
        if not isinstance(schema, dict):
            raise Swagger2ConversionError("Response schema must be an object.")
        response_schema = deepcopy(schema)
        if response_schema.get("type") == "file":
            response_schema = {"type": "string", "format": "binary"}
            _note("approximated", "response.schema", "type: file became a binary string")
        # Swagger 2 `examples` is keyed by media type; OpenAPI 3 keeps the
        # same value on the media-type object, which G10 replays.
        documented = response.get("examples")
        documented = documented if isinstance(documented, dict) else {}
        converted["content"] = {
            media_type: {
                "schema": deepcopy(response_schema),
                **({"example": deepcopy(documented[media_type])} if media_type in documented else {}),
            }
            for media_type in _media_types(produces)
        }
    headers = response.get("headers")
    if isinstance(headers, dict) and headers:
        converted_headers: dict[str, Any] = {}
        for name, header in headers.items():
            if not isinstance(header, dict):
                raise Swagger2ConversionError(f"Response header {name!r} must be an object.")
            converted_headers[name] = {
                "description": header.get("description", "Response header."),
                "schema": _parameter_schema(header),
                **_collection_serialization({**header, "in": "header"}, f"response header {name}"),
            }
        converted["headers"] = converted_headers
    elif headers is not None and not isinstance(headers, dict):
        raise Swagger2ConversionError("Response headers must be an object.")
    return converted


def _resolve_parameter(
    parameter: dict[str, Any], globals_: dict[str, Any], context: str
) -> dict[str, Any]:
    seen: set[str] = set()
    while "$ref" in parameter:
        if set(parameter) != {"$ref"}:
            raise Swagger2ConversionError(f"{context}: parameter $ref cannot have sibling fields.")
        ref = parameter["$ref"]
        prefix = "#/components/parameters/"
        if not isinstance(ref, str) or not ref.startswith(prefix):
            raise Swagger2ConversionError(f"{context}: unsupported parameter reference {ref!r}.")
        name = ref[len(prefix):].replace("~1", "/").replace("~0", "~")
        if not name or "/" in ref[len(prefix):] or name not in globals_:
            raise Swagger2ConversionError(f"{context}: unresolved parameter reference {ref!r}.")
        if name in seen:
            raise Swagger2ConversionError(f"{context}: cyclic parameter reference {ref!r}.")
        seen.add(name)
        parameter = globals_[name]
        if not isinstance(parameter, dict):
            raise Swagger2ConversionError(f"{context}: referenced parameter {name!r} must be an object.")
    return parameter


def _validate_local_refs(document: dict[str, Any]) -> None:
    def visit(value: Any, location: str) -> None:
        if isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, f"{location}/{index}")
        elif isinstance(value, dict):
            if "$ref" in value and not isinstance(value["$ref"], str):
                raise Swagger2ConversionError(f"{location}: $ref must be a string.")
            if value.get("type") == "file":
                raise Swagger2ConversionError(
                    f"{location}: Swagger file schema needs a supported formData or response conversion."
                )
            if "discriminator" in value and isinstance(value["discriminator"], str):
                raise Swagger2ConversionError(
                    f"{location}: Swagger string discriminator needs an OpenAPI 3 mapping review."
                )
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/"):
                target: Any = document
                for token in ref[2:].split("/"):
                    key = token.replace("~1", "/").replace("~0", "~")
                    if not isinstance(target, dict) or key not in target:
                        raise Swagger2ConversionError(f"{location}: unresolved local reference {ref!r}.")
                    target = target[key]
            for key, item in value.items():
                visit(item, f"{location}/{key}")

    visit(document, "document")


def _convert_security_scheme(scheme: dict[str, Any]) -> dict[str, Any]:
    kind = scheme.get("type")
    if kind == "basic":
        return {"type": "http", "scheme": "basic"}
    if kind == "apiKey":
        return {key: deepcopy(scheme[key]) for key in ("type", "name", "in", "description") if key in scheme}
    if kind != "oauth2":
        raise Swagger2ConversionError(f"Unsupported Swagger security scheme type {kind!r}.")

    flow_name = {
        "implicit": "implicit",
        "password": "password",
        "application": "clientCredentials",
        "accessCode": "authorizationCode",
    }.get(scheme.get("flow"))
    if flow_name is None:
        raise Swagger2ConversionError(f"Unsupported Swagger OAuth flow {scheme.get('flow')!r}.")
    flow: dict[str, Any] = {"scopes": deepcopy(scheme.get("scopes") or {})}
    if flow_name in {"implicit", "authorizationCode"} and scheme.get("authorizationUrl"):
        flow["authorizationUrl"] = scheme["authorizationUrl"]
    if flow_name in {"password", "clientCredentials", "authorizationCode"} and scheme.get("tokenUrl"):
        flow["tokenUrl"] = scheme["tokenUrl"]
    for required_url in ({"implicit": ("authorizationUrl",),
                          "authorizationCode": ("authorizationUrl", "tokenUrl"),
                          "password": ("tokenUrl",), "clientCredentials": ("tokenUrl",)})[flow_name]:
        if required_url not in flow:
            raise Swagger2ConversionError(f"OAuth flow {flow_name!r} needs {required_url}.")
    converted: dict[str, Any] = {"type": "oauth2", "flows": {flow_name: flow}}
    if "description" in scheme:
        converted["description"] = scheme["description"]
    return converted


def _convert_operation(
    operation: dict[str, Any], path_parameters: list[dict[str, Any]],
    global_parameters: dict[str, Any], consumes: Any, produces: Any, context: str,
) -> dict[str, Any]:
    converted = {
        key: deepcopy(value)
        for key, value in operation.items()
        if key in {"tags", "summary", "description", "externalDocs", "operationId", "deprecated", "security"}
    }
    if _reporting():
        _note_unhandled(operation, _HANDLED_OPERATION_KEYS, "operation")
        for kind in ("consumes", "produces"):
            if len(operation.get(kind) or []) > 1:
                _note("approximated", f"operation.{kind}", "multiple media types became ordered content entries; "
                      "Govi Testing Engine picks JSON when declared, else the first")
    normal_parameters: list[dict[str, Any]] = []
    normal_keys: set[tuple[str, str]] = set()
    body_parameter: dict[str, Any] | None = None
    form_parameters: list[dict[str, Any]] = []
    local_parameters = operation.get("parameters", [])
    if not isinstance(local_parameters, list):
        raise Swagger2ConversionError(f"{context}: parameters must be a list.")
    for parameter in [*path_parameters, *local_parameters]:
        if not isinstance(parameter, dict):
            raise Swagger2ConversionError(f"{context}: each parameter must be an object.")
        original_ref = parameter.get("$ref")
        parameter = _resolve_parameter(parameter, global_parameters, context)
        location = parameter.get("in")
        if location == "body":
            if body_parameter is not None:
                if not _reporting():
                    raise Swagger2ConversionError(f"{context}: multiple body parameters cannot become one requestBody.")
                _note("blocking", f"parameter body.{parameter.get('name')}",
                      "multiple body parameters cannot become one requestBody")
                continue
            body_parameter = parameter
        elif location == "formData":
            form_parameters.append(parameter)
        else:
            try:
                converted_parameter = _convert_parameter(parameter, context)
            except _UnsupportedSerialization as exc:
                if not _reporting():
                    raise
                where = f"parameter {parameter.get('in')}.{parameter.get('name')}"
                if parameter.get("required") or parameter.get("in") == "path":
                    _note("blocking", where, str(exc).split(": ", 1)[-1])
                    converted_parameter = _convert_parameter(parameter, context, serialize=False)
                else:
                    _note("lost", where, str(exc).split(": ", 1)[-1] + " The optional parameter was dropped.")
                    continue
            key = (converted_parameter["in"], converted_parameter["name"])
            if key in normal_keys:
                raise Swagger2ConversionError(
                    f"{context}: duplicate parameter {key[1]!r} in {key[0]!r}; "
                    "path and operation overrides need manual review."
                )
            normal_keys.add(key)
            normal_parameters.append({"$ref": original_ref} if original_ref else converted_parameter)
    if body_parameter is not None and form_parameters:
        if not _reporting():
            raise Swagger2ConversionError(f"{context}: body and formData parameters cannot be combined.")
        _note("blocking", "requestBody", "body and formData parameters cannot be combined; the formData "
              "parameters were dropped")
        form_parameters = []
    if normal_parameters:
        converted["parameters"] = normal_parameters
    if body_parameter is not None:
        if not isinstance(body_parameter.get("schema"), dict) or not body_parameter["schema"]:
            raise Swagger2ConversionError(f"{context}: body parameter needs an object-valued schema.")
        converted["requestBody"] = {
            "required": bool(body_parameter.get("required", False)),
            "description": body_parameter.get("description", ""),
            "content": {
                media_type: {"schema": deepcopy(body_parameter.get("schema") or {})}
                for media_type in _media_types(operation.get("consumes", consumes))
            },
        }
    elif form_parameters:
        properties: dict[str, Any] = {}
        encoding: dict[str, Any] = {}
        required: list[str] = []
        has_file = False
        for item in form_parameters:
            name = item.get("name")
            if not isinstance(name, str) or not name:
                raise Swagger2ConversionError(f"{context}: formData parameter needs a name.")
            if name in properties:
                raise Swagger2ConversionError(f"{context}: duplicate formData parameter {name!r}.")
            schema = _parameter_schema(item)
            if not schema:
                raise Swagger2ConversionError(f"{context}: formData parameter {name!r} needs a type.")
            if item.get("type") == "file":
                if "collectionFormat" in item:
                    raise Swagger2ConversionError(
                        f"{context}: file formData parameter {name!r} cannot use collectionFormat."
                    )
                has_file = True
            else:
                serialization = _collection_serialization(item, f"{context} formData {name}")
                if serialization:
                    encoding[name] = serialization
            properties[name] = schema
            if item.get("required"):
                required.append(name)
        schema: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            schema["required"] = required
        form_media = _media_types(
            operation.get("consumes", consumes),
            "multipart/form-data" if has_file else "application/x-www-form-urlencoded",
        )
        allowed = {"multipart/form-data"} if has_file else {"multipart/form-data", "application/x-www-form-urlencoded"}
        if any(media_type not in allowed for media_type in form_media):
            message = (
                f"{context}: formData requires {'multipart/form-data' if has_file else 'form media type'}; "
                f"got {form_media!r}."
            )
            if not _reporting():
                raise Swagger2ConversionError(message)
            _note("blocking", "requestBody", message.split(": ", 1)[-1])
            form_media = [media_type for media_type in form_media if media_type in allowed] or sorted(allowed)[:1]
        converted["requestBody"] = {
            "required": bool(required),
            "content": {
                media_type: {"schema": deepcopy(schema), **({"encoding": deepcopy(encoding)} if encoding else {})}
                for media_type in form_media
            },
        }
    responses = operation.get("responses")
    if not isinstance(responses, dict) or not responses:
        raise Swagger2ConversionError(f"{context}: responses must be a nonempty object.")
    converted["responses"] = {
        str(status): _convert_response(response, operation.get("produces", produces))
        for status, response in responses.items()
        if isinstance(response, dict)
    }
    if len(converted["responses"]) != len(responses):
        raise Swagger2ConversionError(f"{context}: every response must be an object.")
    return converted


def convert_swagger2_to_openapi3(document: dict[str, Any]) -> dict[str, Any]:
    """Return a conservative OpenAPI 3.0.3 draft from a Swagger 2.0 document.

    Strict: anything it cannot convert faithfully raises Swagger2ConversionError.
    Use ``convert_swagger2_with_report`` to keep going and get a loss report."""
    return _convert(document)


def convert_swagger2_with_report(document: dict[str, Any]) -> tuple[dict[str, Any], ConversionReport]:
    """Convert, but record what was lost/approximated instead of failing on
    per-operation problems. Each operation carries an ``x-vqa-conversion``
    extension (``{"blocking": [...], "lost": [...]}``) that the contract loader
    exposes as ``Operation.conversion_blocking``; an operation with a blocking
    entry must not be executed. Document-level structural errors still raise."""
    report = ConversionReport()
    report_token = _report_var.set(report)
    try:
        converted = _convert(document)
    finally:
        _report_var.reset(report_token)
    return converted, report


def _convert(document: dict[str, Any]) -> dict[str, Any]:
    if not is_swagger2(document):
        raise Swagger2ConversionError("Expected a Swagger 2.0 document with `swagger: '2.0'`.")
    if not isinstance(document.get("info"), dict) or not isinstance(document.get("paths"), dict):
        raise Swagger2ConversionError("Swagger 2.0 document needs object-valued `info` and `paths` sections.")

    source = _translate_nullable(_rewrite_refs(document))
    if _reporting():
        _note_unhandled(document, _HANDLED_DOCUMENT_KEYS, "document")
        _scan_schema_losses(source.get("definitions"), "definitions")
        source = _normalize_discriminators(source, "document")
        if isinstance(source.get("definitions"), dict):
            source = {**source, "definitions": _normalize_schema_files(source["definitions"], "definitions")}
    converted: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": deepcopy(source["info"]),
        "paths": {},
        "x-vqa-source-format": "swagger-2.0",
    }
    for key in ("tags", "externalDocs", "security"):
        if key in source:
            converted[key] = deepcopy(source[key])
    bad_schemes: set[str] = set()
    if isinstance(source.get("securityDefinitions"), dict) and _reporting():
        for name, scheme in source["securityDefinitions"].items():
            try:
                _convert_security_scheme(scheme if isinstance(scheme, dict) else {})
            except Swagger2ConversionError as exc:
                bad_schemes.add(name)
                _note("blocking", f"securityDefinitions.{name}", str(exc))
    host = source.get("host")
    if host:
        base_path = str(source.get("basePath") or "")
        converted["servers"] = [{"url": f"{scheme}://{host}{base_path}"} for scheme in _media_types(source.get("schemes"), "https")]

    global_parameters = source.get("parameters", {})
    if not isinstance(global_parameters, dict):
        raise Swagger2ConversionError("Global parameters must be an object.")
    path_item_keys = {"parameters", "$ref", "summary", "description", "servers"}
    for path, path_item in source["paths"].items():
        if not isinstance(path_item, dict):
            raise Swagger2ConversionError(f"Path {path!r} must be an object.")
        target: dict[str, Any] = {
            key: deepcopy(value) for key, value in path_item.items() if key in {"summary", "description", "$ref"}
        }
        inherited = path_item.get("parameters", [])
        if not isinstance(inherited, list) or any(not isinstance(item, dict) for item in inherited):
            raise Swagger2ConversionError(f"Path {path!r} parameters must be a list of objects.")
        for method, operation in path_item.items():
            if method.lower() in {"get", "put", "post", "delete", "options", "head", "patch"}:
                if not isinstance(operation, dict):
                    raise Swagger2ConversionError(f"{method.upper()} {path}: operation must be an object.")
                key = f"{method.upper()} {path}"
                report = _report_var.get()
                token = _operation_var.set(key)
                if report is not None:
                    report.operations.append(key)
                    for name in sorted(bad_schemes):
                        required = operation.get("security", source.get("security")) or []
                        if any(name in requirement for requirement in required if isinstance(requirement, dict)):
                            _note("blocking", f"security.{name}", "the operation requires a security scheme "
                                  "type this converter cannot represent")
                try:
                    target[method] = _convert_operation(
                        operation, inherited, global_parameters,
                        source.get("consumes"), source.get("produces"), key,
                    )
                finally:
                    _operation_var.reset(token)
                if report is not None:
                    target[method]["x-vqa-conversion"] = {
                        kind: [e.text() for e in report.for_operation(key, kind)] for kind in ("blocking", "lost")
                    }
            elif method not in path_item_keys and method.lower() not in {"get", "put", "post", "delete", "options", "head", "patch"}:
                target[method] = deepcopy(operation)
        converted["paths"][path] = target

    components: dict[str, Any] = {}
    if isinstance(source.get("definitions"), dict):
        components["schemas"] = deepcopy(source["definitions"])
    if global_parameters:
        converted_globals: dict[str, Any] = {}
        for name, parameter in global_parameters.items():
            if not isinstance(parameter, dict):
                raise Swagger2ConversionError(f"Global parameter {name!r} must be an object.")
            resolved = _resolve_parameter(parameter, global_parameters, f"global parameter {name}")
            if resolved.get("in") != "body" and resolved.get("in") != "formData":
                converted_globals[name] = _convert_parameter(resolved, f"global parameter {name}")
        if converted_globals:
            components["parameters"] = converted_globals
    if isinstance(source.get("responses"), dict):
        components["responses"] = {
            name: _convert_response(response if isinstance(response, dict) else {}, source.get("produces"))
            for name, response in source["responses"].items()
        }
    if isinstance(source.get("securityDefinitions"), dict):
        components["securitySchemes"] = {
            # An unrepresentable scheme (already reported as blocking) keeps a
            # name-only placeholder so the document and its references stay valid.
            name: {"type": "http", "scheme": "vqa-unsupported"} if name in bad_schemes
            else _convert_security_scheme(scheme)
            for name, scheme in source["securityDefinitions"].items()
            if isinstance(scheme, dict)
        }
    if components:
        converted["components"] = components
    _validate_local_refs(converted)
    return converted
