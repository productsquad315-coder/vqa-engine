"""Deterministic hostile-input corpus for specs and config files.

Everything is generated locally from a seed so a failure reproduces from
(case name, seed) alone. Nothing here touches the network; the external-$ref
cases point at a caller-supplied local counting server.
"""
from __future__ import annotations

import copy
import json
import random
from typing import Any

PATH_SEP = chr(92)


def base_spec() -> dict[str, Any]:
    return {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "paths": {
            "/things/{thing_id}": {
                "get": {
                    "operationId": "getThing",
                    "parameters": [{"name": "thing_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "ok"}},
                },
                "put": {
                    "operationId": "putThing",
                    "parameters": [{"name": "thing_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {
                            "type": "object", "required": ["name"],
                            "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 20},
                                           "count": {"type": "integer", "minimum": 0, "maximum": 10}},
                        }}},
                    },
                    "responses": {"200": {"description": "ok"}},
                },
            }
        },
    }


def _js(doc: Any) -> bytes:
    return json.dumps(doc).encode("utf-8")


def _with_body_schema(schema: Any) -> dict[str, Any]:
    spec = base_spec()
    spec["paths"]["/things/{thing_id}"]["put"]["requestBody"]["content"]["application/json"]["schema"] = schema
    return spec


def _single_post(schema: Any, **extra: Any) -> dict[str, Any]:
    spec = {**base_spec(), **extra}
    spec["paths"] = {"/a": {"post": {
        "operationId": "a",
        "requestBody": {"required": True, "content": {"application/json": {"schema": schema}}},
        "responses": {"200": {"description": "x"}},
    }}}
    return spec


def _ok() -> dict[str, Any]:
    return {"200": {"description": "x"}}


def _deep_body_spec(depth: int, open_: str, close: str) -> bytes:
    """Nested JSON built as text: json.dumps itself recurses and would fail."""
    schema = open_ * depth + '{"type":"string"}' + close * depth
    doc = json.dumps(_with_body_schema({"type": "string"}))
    return doc.replace('"schema": {"type": "string"}', '"schema": ' + schema, 1).encode()


def yaml_bomb(levels: int = 10, fanout: int = 10) -> bytes:
    lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x, x]"]
    for i in range(1, levels):
        refs = ", ".join([f"*a{i - 1}"] * fanout)
        lines.append(f"a{i}: &a{i} [{refs}]")
    body = chr(10).join("  " + line for line in lines)
    head = "openapi: 3.0.3\ninfo: {title: t, version: '1'}\npaths: {}\nx-bomb:\n".replace("\\n", chr(10))
    return (head + body + chr(10)).encode()


def spec_corpus(seed: int = 1, external_url: str = "http://127.0.0.1:9") -> dict[str, bytes]:
    rng = random.Random(seed)
    good = _js(base_spec())
    nl = chr(10).encode()
    out: dict[str, bytes] = {
        "empty": b"",
        "whitespace": b"  " + nl + b" ",
        "null": b"null",
        "top_list": b"[1, 2, 3]",
        "top_string": b'"hello"',
        "top_number": b"42",
        "truncated_json": good[: len(good) // 2],
        "truncated_yaml": b"openapi: 3.0.3" + nl + b"info: {title: t" + nl + b"paths:",
        "bom_json": b"\xef\xbb\xbf" + good,
        "utf16_json": good.decode().encode("utf-16"),
        "latin1_bytes": good.replace(b'"t"', b'"caf\xe9"'),
        "binary_garbage": bytes(rng.randrange(256) for _ in range(512)),
        "nul_bytes": good[:20] + b"\x00\x00" + good[20:],
        "duplicate_keys": b'{"openapi":"3.0.3","openapi":"3.1.0","info":{"title":"t","version":"1"},"paths":{}}',
        "paths_is_list": _js({"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": []}),
        "paths_is_string": _js({"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": "x"}),
        "path_item_is_list": _js({"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": {"/a": []}}),
        "operation_is_string": _js({"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": {"/a": {"get": "x"}}}),
        "yaml_bomb": yaml_bomb(),
        "yaml_self_alias": b"openapi: 3.0.3" + nl + b"info: &a {title: t, version: '1', self: *a}" + nl + b"paths: {}" + nl,
        "yaml_python_tag": b"openapi: !!python/object/apply:os.system ['echo pwned']" + nl,
    }
    out["deep_array_1500"] = _deep_body_spec(1500, '{"type":"array","items":', '}')
    out["deep_object_1500"] = _deep_body_spec(1500, '{"type":"object","properties":{"n":', '}}')
    out["deep_allof_3000"] = _deep_body_spec(3000, '{"allOf":[', ']}')
    out["huge_enum_300k"] = _js(_with_body_schema({"type": "object", "properties": {"e": {"type": "string", "enum": [f"v{i}" for i in range(300_000)]}}}))
    out["huge_maxlength"] = _js(_with_body_schema({"type": "object", "required": ["s"], "properties": {"s": {"type": "string", "minLength": 2 ** 31, "maxLength": 2 ** 31 + 5}}}))
    out["huge_array_bounds"] = _js(_with_body_schema({"type": "object", "required": ["a"], "properties": {"a": {"type": "array", "items": {"type": "string"}, "minItems": 2 ** 31, "maxItems": 2 ** 40}}}))
    out["huge_int_bounds"] = _js(_with_body_schema({"type": "object", "required": ["n"], "properties": {"n": {"type": "integer", "minimum": -(10 ** 400), "maximum": 10 ** 400}}}))
    out["nan_inf_bounds"] = (
        b'{"openapi":"3.0.3","info":{"title":"t","version":"1"},"paths":{"/a":{"get":{"operationId":"a",'
        b'"responses":{"200":{"description":"x"}},"parameters":[{"name":"q","in":"query","schema":{"type":"number","minimum":NaN,"maximum":Infinity}}]}}}}'
    )
    out["negative_lengths"] = _js(_with_body_schema({"type": "object", "required": ["s"], "properties": {"s": {"type": "string", "minLength": -5, "maxLength": -1}}}))
    out["min_greater_than_max"] = _js(_with_body_schema({"type": "object", "required": ["s", "n"], "properties": {"s": {"type": "string", "minLength": 10, "maxLength": 2}, "n": {"type": "integer", "minimum": 9, "maximum": 1}}}))
    out["unknown_format"] = _js(_with_body_schema({"type": "object", "required": ["s"], "properties": {"s": {"type": "string", "format": "x-made-up/format"}}}))
    out["oneof_500"] = _js(_with_body_schema({"oneOf": [{"type": "object", "required": [f"k{i}"], "properties": {f"k{i}": {"type": "string"}}} for i in range(500)]}))
    out["allof_cycle"] = _js(_single_post({"$ref": "#/components/schemas/A"}, components={"schemas": {"A": {"allOf": [{"$ref": "#/components/schemas/A"}]}}}))
    out["self_ref"] = _js(_single_post({"$ref": "#/components/schemas/N"}, components={"schemas": {"N": {"type": "object", "required": ["next"], "properties": {"next": {"$ref": "#/components/schemas/N"}}}}}))
    out["ref_missing"] = _js(_with_body_schema({"$ref": "#/components/schemas/Nope"}))
    out["ref_siblings"] = _js(_single_post({"$ref": "#/components/schemas/S", "maxLength": 3}, components={"schemas": {"S": {"type": "string"}}}))
    out["ref_external_http"] = _js(_with_body_schema({"$ref": external_url + "/schema.json#/Evil"}))
    out["ref_external_file"] = _js(_with_body_schema({"$ref": "file:///etc/passwd#/x"}))
    out["ref_external_relative"] = _js(_with_body_schema({"$ref": "../../secret.json#/x"}))
    out["ref_not_string"] = _js(_with_body_schema({"$ref": 5}))
    out["type_array_31"] = _js(_single_post(
        {"type": "object", "required": ["s"], "properties": {"s": {"type": ["string", "null"], "maxLength": 4}, "t": {"type": []}, "u": {"type": [1, None]}}},
        openapi="3.1.0"))
    out["type_wrong_type"] = _js(_with_body_schema({"type": {"x": 1}, "properties": {"a": {"type": "object"}}}))
    out["properties_is_list"] = _js(_with_body_schema({"type": "object", "properties": ["a", "b"], "required": "name"}))
    out["required_not_in_properties"] = _js(_with_body_schema({"type": "object", "required": ["ghost", 5, None], "properties": {"a": {"type": "string"}}}))
    out["enum_empty_and_mixed"] = _js(_with_body_schema({"type": "object", "required": ["e", "f"], "properties": {"e": {"enum": []}, "f": {"enum": [1, "a", None, {"x": 1}, [1]]}}}))
    out["pattern_catastrophic"] = _js(_with_body_schema({"type": "object", "required": ["s"], "properties": {"s": {"type": "string", "pattern": "(a+)+$"}}}))
    out["pattern_invalid"] = _js(_with_body_schema({"type": "object", "required": ["s"], "properties": {"s": {"type": "string", "pattern": "([unclosed"}}}))
    spec = base_spec()
    spec["paths"] = {
        "/a/{x": {"get": {"operationId": "a", "responses": _ok()}},
        "/b/x}": {"get": {"operationId": "b", "responses": _ok()}},
        "/c/{}": {"get": {"operationId": "c", "responses": _ok()}},
        "/d/{{y}}": {"get": {"operationId": "d", "responses": _ok()}},
    }
    out["path_unmatched_braces"] = _js(spec)
    spec = base_spec()
    spec["paths"] = {"/a": {"get": {"operationId": "dup", "responses": _ok()}}, "/b": {"get": {"operationId": "dup", "responses": _ok()}}}
    out["duplicate_operation_ids"] = _js(spec)
    for label, op_id in {
        "opid_slash": "../../etc/passwd",
        "opid_backslash": "a" + PATH_SEP + "b",
        "opid_control": "a" + chr(0) + chr(27) + "[31mb" + chr(10) + "c",
        "opid_windows_reserved": "CON",
        "opid_trailing_dot": "name.",
        "opid_unicode": "café‮",
        "opid_huge": "x" * 100_000,
        "opid_number": 5,
        "opid_list": ["a"],
        "opid_case_collide": "Dup",
    }.items():
        spec = base_spec()
        spec["paths"] = {"/a": {"get": {"operationId": op_id, "responses": _ok()}}, "/b": {"get": {"operationId": "dup", "responses": _ok()}}}
        out[label] = _js(spec)
    spec = base_spec()
    spec["servers"] = [{"url": "javascript:alert(1)"}, {"url": "http://[::1"}, {"url": ""}, {"url": "{scheme}://{host}", "variables": {}}, {"url": 5}, "x"]
    out["weird_servers"] = _js(spec)
    spec = base_spec()
    spec["security"] = [{"Undefined": []}]
    spec["paths"]["/things/{thing_id}"]["get"]["security"] = [{"AlsoUndefined": []}, {}]
    spec["components"] = {"securitySchemes": {"apiKey": {"type": "apiKey", "in": "header"}, "b2": {"type": "http", "scheme": 5}}}
    out["security_undefined"] = _js(spec)
    spec = base_spec()
    spec["components"] = {"securitySchemes": []}
    out["security_schemes_list"] = _js(spec)
    spec = base_spec()
    spec["paths"]["/things/{thing_id}"]["get"]["parameters"] = [{"name": 5, "in": "path"}, {"in": "query"}, "x", {"name": "q", "in": "weird"}]
    out["bad_parameters"] = _js(spec)
    spec = base_spec()
    spec["paths"]["/things/{thing_id}"]["get"]["responses"] = {"200": None, "default": [], "XXX": {"description": "x", "content": {"application/json": None}}}
    out["bad_responses"] = _js(spec)
    spec = base_spec()
    spec["paths"]["/things/{thing_id}"]["put"]["requestBody"] = {"content": {"application/json": {"schema": {"type": "object"}, "encoding": {"a": "x", "b": {"style": 5}}}}}
    out["bad_request_body"] = _js(spec)
    spec = base_spec()
    spec["paths"] = {
        f"/r{i}/{{id}}": {"get": {
            "operationId": f"op{i}",
            "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": _ok(),
        }} for i in range(5000)
    }
    out["ops_5000"] = _js(spec)
    return out


def mutate(doc: bytes, seed: int, count: int = 40) -> dict[str, bytes]:
    """Seeded structural/byte mutations of a valid JSON spec."""
    rng = random.Random(seed)
    base = json.loads(doc)
    out: dict[str, bytes] = {}

    def walk(node: Any, trail: list[Any], sink: list[list[Any]]) -> None:
        sink.append(trail)
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, trail + [k], sink)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, trail + [i], sink)

    replacements: list[Any] = [None, 0, -1, 2 ** 70, 1.5, "", "x", [], {}, [None], {"$ref": "#/nope"}, True, "a" * 5000]
    for n in range(count):
        mutated = copy.deepcopy(base)
        trails: list[list[Any]] = []
        walk(mutated, [], trails)
        trail = rng.choice(trails[1:])
        parent = mutated
        for step in trail[:-1]:
            parent = parent[step]
        if rng.choice(["replace", "delete", "replace"]) == "delete":
            del parent[trail[-1]]
        else:
            parent[trail[-1]] = rng.choice(replacements)
        out[f"mut{seed}_{n}"] = _js(mutated)
    raw = _js(base)
    for n in range(10):
        out[f"trunc{seed}_{n}"] = raw[: rng.randrange(1, len(raw))]
        flipped = bytearray(raw)
        flipped[rng.randrange(len(flipped))] = rng.randrange(256)
        out[f"flip{seed}_{n}"] = bytes(flipped)
    return out
