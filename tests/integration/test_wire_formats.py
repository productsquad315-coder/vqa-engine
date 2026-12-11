"""Phase 9: every supported parameter/body style is proven on a REAL local HTTP
server by the bytes it received (query pairs, path target, header values,
form/multipart bodies, Accept/Content-Type)."""

from __future__ import annotations

import json
from urllib.parse import parse_qsl

import pytest
from wire_echo import EchoServer, parse_multipart

from vqa.baseline import QAData, build_baseline
from vqa.config import ResourcesConfig
from vqa.contract import load_contract
from vqa.contract.swagger2 import convert_swagger2_to_openapi3
from vqa.execution.request_exec import RequestConstructionError, execute
from vqa.execution.transport import Transport


@pytest.fixture(scope="module")
def echo():
    server = EchoServer().start()
    yield server
    server.stop()


@pytest.fixture(scope="module")
def transport(echo):
    with Transport(echo.base_url) as t:
        yield t


def _load(tmp_path, document, operation_id="op"):
    if document.get("swagger") == "2.0":
        document = convert_swagger2_to_openapi3(document)
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return load_contract(path).get(operation_id)


def _oas3(path, parameters=(), method="get", body=None, responses=None, extra=None):
    operation = {
        "operationId": "op",
        "parameters": list(parameters),
        "responses": responses or {"200": {"description": "ok"}},
        **(extra or {}),
    }
    if body is not None:
        operation["requestBody"] = body
    return {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": {path: {method: operation}}}


def _swagger2(path, parameters=(), method="get", extra=None, top=None):
    return {
        "swagger": "2.0", "info": {"title": "t", "version": "1"},
        "paths": {path: {method: {
            "operationId": "op", "parameters": list(parameters),
            "responses": {"200": {"description": "ok"}}, **(extra or {}),
        }}},
        **(top or {}),
    }


ARRAY = {"type": "array", "items": {"type": "string"}}


def _swagger_array(name, location, fmt, required=False):
    parameter = {"name": name, "in": location, "type": "array", "items": {"type": "string"}}
    if fmt is not None:
        parameter["collectionFormat"] = fmt
    if required or location == "path":
        parameter["required"] = True
    return parameter


def _oas3_array(name, location, style=None, explode=None, extensions=None):
    parameter = {"name": name, "in": location, "schema": ARRAY, **(extensions or {})}
    if location == "path":
        parameter["required"] = True
    if style is not None:
        parameter["style"] = style
    if explode is not None:
        parameter["explode"] = explode
    return parameter


# -- query --------------------------------------------------------------------

QUERY_CASES = [
    # id, swagger collectionFormat, OpenAPI 3 (style, explode, extensions), expected decoded pairs, raw query
    ("explode-default", None, ("form", True, None), [("v", "a b"), ("v", "c")], "v=a%20b&v=c"),
    ("csv", "csv", ("form", False, None), [("v", "a b,c")], "v=a%20b%2Cc"),
    ("multi", "multi", ("form", True, None), [("v", "a b"), ("v", "c")], "v=a%20b&v=c"),
    ("ssv", "ssv", ("spaceDelimited", False, None), [("v", "a b c")], "v=a%20b%20c"),
    ("pipes", "pipes", ("pipeDelimited", False, None), [("v", "a b|c")], "v=a%20b%7Cc"),
    ("tsv", "tsv", ("form", False, {"x-vqa-delimiter": "\t", "x-vqa-collection-format": "tsv"}),
     [("v", "a b\tc")], "v=a%20b%09c"),
]


@pytest.mark.parametrize("case", QUERY_CASES, ids=[c[0] for c in QUERY_CASES])
@pytest.mark.parametrize("dialect", ["swagger2", "openapi3"])
def test_query_array_wire_form(tmp_path, echo, transport, dialect, case):
    _, fmt, (style, explode, extensions), pairs, raw = case
    if dialect == "swagger2":
        document = _swagger2("/q", [_swagger_array("v", "query", None if case[0] == "explode-default" else fmt)])
        if case[0] == "explode-default":
            document = _oas3("/q", [_oas3_array("v", "query")])  # Swagger 2 has no default-explode form
    else:
        document = _oas3("/q", [_oas3_array("v", "query", None if case[0] == "explode-default" else style,
                                            None if case[0] == "explode-default" else explode, extensions)])
    operation = _load(tmp_path, document)
    execute(transport, operation, {"query": {"v": ["a b", "c"]}})
    assert echo.last.query == raw
    assert parse_qsl(echo.last.query, keep_blank_values=True) == pairs


def test_query_objects_on_the_wire(tmp_path, echo, transport):
    obj = {"type": "object", "properties": {"r": {"type": "integer"}, "g": {"type": "integer"}}}
    for style, explode, raw in [
        ("form", True, "r=1&g=2"),
        ("form", False, "c=r%2C1%2Cg%2C2"),
        ("deepObject", True, "c%5Br%5D=1&c%5Bg%5D=2"),
        ("pipeDelimited", False, "c=r%7C1%7Cg%7C2"),
        ("spaceDelimited", False, "c=r%201%20g%202"),
    ]:
        parameter = {"name": "c", "in": "query", "schema": obj, "style": style, "explode": explode}
        operation = _load(tmp_path, _oas3("/q", [parameter]))
        execute(transport, operation, {"query": {"c": {"r": 1, "g": 2}}})
        assert echo.last.query == raw, (style, explode)


# -- path ---------------------------------------------------------------------

PATH_CASES = [
    # id, swagger fmt (None = n/a), OpenAPI 3 (style, explode, extensions), expected request path
    ("simple", "csv", ("simple", False, None), "/items/a%20b,c"),
    ("simple-explode", None, ("simple", True, None), "/items/a%20b,c"),
    ("label", None, ("label", False, None), "/items/.a%20b,c"),
    ("label-explode", None, ("label", True, None), "/items/.a%20b.c"),
    ("matrix", None, ("matrix", False, None), "/items/;id=a%20b,c"),
    ("matrix-explode", None, ("matrix", True, None), "/items/;id=a%20b;id=c"),
    ("ssv", "ssv", ("simple", False, {"x-vqa-delimiter": " "}), "/items/a%20b%20c"),
    ("pipes", "pipes", ("simple", False, {"x-vqa-delimiter": "|"}), "/items/a%20b%7Cc"),
    ("tsv", "tsv", ("simple", False, {"x-vqa-delimiter": "\t"}), "/items/a%20b%09c"),
]


@pytest.mark.parametrize("case", PATH_CASES, ids=[c[0] for c in PATH_CASES])
@pytest.mark.parametrize("dialect", ["swagger2", "openapi3"])
def test_path_array_wire_form(tmp_path, echo, transport, dialect, case):
    name, fmt, (style, explode, extensions), expected = case
    if dialect == "swagger2":
        if fmt is None:
            pytest.skip("OpenAPI 3 only: Swagger 2 has no label/matrix/explode path styles")
        document = _swagger2("/items/{id}", [_swagger_array("id", "path", fmt)])
    else:
        document = _oas3("/items/{id}", [_oas3_array("id", "path", style, explode, extensions)])
    operation = _load(tmp_path, document)
    value = ["a", "b", "c"] if name == "ssv" else ["a b", "c"]
    execute(transport, operation, {"path": {"id": value}})
    assert echo.last.path == expected


def test_path_scalar_styles_and_objects(tmp_path, echo, transport):
    obj = {"type": "object", "properties": {"r": {"type": "integer"}}}
    for style, explode, value, expected in [
        ("label", False, "x y", "/o/.x%20y"),
        ("matrix", False, "x y", "/o/;id=x%20y"),
        ("simple", True, {"r": 1, "g": 2}, "/o/r=1,g=2"),
        ("simple", False, {"r": 1, "g": 2}, "/o/r,1,g,2"),
        ("label", True, {"r": 1, "g": 2}, "/o/.r=1.g=2"),
        ("label", False, {"r": 1, "g": 2}, "/o/.r.1.g.2"),
        ("matrix", True, {"r": 1, "g": 2}, "/o/;r=1;g=2"),
        ("matrix", False, {"r": 1, "g": 2}, "/o/;id=r,1,g,2"),
    ]:
        parameter = {"name": "id", "in": "path", "required": True, "style": style, "explode": explode,
                     "schema": obj if isinstance(value, dict) else {"type": "string"}}
        operation = _load(tmp_path, _oas3("/o/{id}", [parameter]))
        execute(transport, operation, {"path": {"id": value}})
        assert echo.last.path == expected, (style, explode, value)


# -- header -------------------------------------------------------------------

HEADER_CASES = [
    ("csv", "csv", {}, "a b,c"),
    ("ssv", "ssv", {"x-vqa-delimiter": " "}, "a b c"),
    ("pipes", "pipes", {"x-vqa-delimiter": "|"}, "a b|c"),
    ("tsv", "tsv", {"x-vqa-delimiter": "\t"}, "a b\tc"),
]


@pytest.mark.parametrize("case", HEADER_CASES, ids=[c[0] for c in HEADER_CASES])
@pytest.mark.parametrize("dialect", ["swagger2", "openapi3"])
def test_header_array_wire_form(tmp_path, echo, transport, dialect, case):
    _, fmt, extensions, expected = case
    if dialect == "swagger2":
        document = _swagger2("/h", [_swagger_array("X-List", "header", fmt)])
    else:
        document = _oas3("/h", [_oas3_array("X-List", "header", "simple", False, extensions)])
    operation = _load(tmp_path, document)
    execute(transport, operation, {"headers": {"X-List": ["a b", "c"]}})
    assert echo.last.header("X-List") == expected


def test_header_object_simple_styles(tmp_path, echo, transport):
    obj = {"type": "object", "properties": {"r": {"type": "integer"}}}
    for explode, expected in [(False, "r,1,g,2"), (True, "r=1,g=2")]:
        parameter = {"name": "X-Obj", "in": "header", "schema": obj, "style": "simple", "explode": explode}
        operation = _load(tmp_path, _oas3("/h", [parameter]))
        execute(transport, operation, {"headers": {"X-Obj": {"r": 1, "g": 2}}})
        assert echo.last.header("X-Obj") == expected


# -- urlencoded forms ---------------------------------------------------------

FORM_CASES = [
    ("multi", "multi", "tags=a+b&tags=c"),
    ("csv", "csv", "tags=a+b%2Cc"),
    ("ssv", "ssv", "tags=a+b+c"),
    ("pipes", "pipes", "tags=a+b%7Cc"),
    ("tsv", "tsv", "tags=a+b%09c"),
]


@pytest.mark.parametrize("case", FORM_CASES, ids=[c[0] for c in FORM_CASES])
def test_urlencoded_form_array_wire_form(tmp_path, echo, transport, case):
    _, fmt, expected_tags = case
    document = _swagger2("/f", [
        {"name": "tags", "in": "formData", "type": "array", "items": {"type": "string"}, "collectionFormat": fmt},
        {"name": "active", "in": "formData", "type": "boolean"},
        {"name": "note", "in": "formData", "type": "string"},
    ], method="post", top={"consumes": ["application/x-www-form-urlencoded"]})
    operation = _load(tmp_path, document)
    value = ["a", "b", "c"] if fmt == "ssv" else ["a b", "c"]
    execute(transport, operation, {"body": {"tags": value, "active": True, "note": "x&y=z"}})
    received = echo.last
    assert received.header("Content-Type") == "application/x-www-form-urlencoded"
    assert received.body.decode() == f"{expected_tags}&active=true&note=x%26y%3Dz"


def test_urlencoded_form_default_repeats_keys_and_encodes_booleans(tmp_path, echo, transport):
    body = {"required": True, "content": {"application/x-www-form-urlencoded": {"schema": {
        "type": "object", "properties": {"ids": {"type": "array", "items": {"type": "integer"}},
                                         "on": {"type": "boolean"}},
    }}}}
    operation = _load(tmp_path, _oas3("/f", method="post", body=body))
    execute(transport, operation, {"body": {"ids": [1, 2], "on": False}})
    assert echo.last.body == b"ids=1&ids=2&on=false"


def test_urlencoded_form_object_encoding_styles(tmp_path, echo, transport):
    body = {"required": True, "content": {"application/x-www-form-urlencoded": {
        "schema": {"type": "object", "properties": {"ids": {"type": "array", "items": {"type": "integer"}}}},
        "encoding": {"ids": {"style": "pipeDelimited", "explode": False}},
    }}}
    operation = _load(tmp_path, _oas3("/f", method="post", body=body))
    execute(transport, operation, {"body": {"ids": [1, 2]}})
    assert echo.last.body == b"ids=1%7C2"


# -- multipart ----------------------------------------------------------------

def _upload_swagger(file_required):
    return _swagger2("/upload", [
        {"name": "note", "in": "formData", "type": "string"},
        {"name": "file", "in": "formData", "type": "file", "required": file_required},
        {"name": "tags", "in": "formData", "type": "array", "items": {"type": "string"},
         "collectionFormat": "multi"},
    ], method="post", top={"consumes": ["multipart/form-data"]})


def test_multipart_file_field_arrives_with_boundary_filename_and_bytes(tmp_path, echo, transport):
    operation = _load(tmp_path, _upload_swagger(True))
    baseline = build_baseline(operation, QAData(), ResourcesConfig())
    assert baseline.synthesized_upload is False  # the required file is already in the baseline
    execute(transport, operation, {"body": {**baseline.body, "note": "hi", "tags": ["a", "b"]}})
    received = echo.last
    parts = parse_multipart(received.header("Content-Type"), received.body)
    by_name = [(p["name"], p["filename"], p["content_type"], p["data"]) for p in parts]
    assert ("file", "vqa-upload.txt", "text/plain", baseline.body["file"].encode()) in by_name
    assert ("note", None, None, b"hi") in by_name
    assert [p[3] for p in by_name if p[0] == "tags"] == [b"a", b"b"]  # repeated parts


def test_optional_file_gets_a_synthesized_upload_only_in_the_baseline(tmp_path, echo, transport):
    operation = _load(tmp_path, _upload_swagger(False))
    baseline = build_baseline(operation, QAData(), ResourcesConfig())
    assert baseline.synthesized_upload is True
    assert baseline.provenance["body.file"].origin.startswith("synthesized upload")
    execute(transport, operation, {"body": baseline.body})
    received = echo.last
    assert received.header("Content-Type").startswith("multipart/form-data; boundary=")
    parts = parse_multipart(received.header("Content-Type"), received.body)
    assert [(p["name"], p["filename"], p["content_type"], p["data"]) for p in parts] == [
        ("file", "vqa-upload.txt", "text/plain", b"vqa-upload"),
    ]
    # Deterministic: the same request is byte-identical.
    first = received.body
    execute(transport, operation, {"body": baseline.body})
    assert echo.last.body == first


def test_a_rule_that_removes_the_file_still_sends_a_real_multipart_envelope(tmp_path, echo, transport):
    operation = _load(tmp_path, _upload_swagger(False))
    execute(transport, operation, {"body": {}})
    received = echo.last
    assert received.header("Content-Type").startswith("multipart/form-data; boundary=")
    assert parse_multipart(received.header("Content-Type"), received.body) == []


def test_non_multipart_operation_gets_no_synthesized_upload(tmp_path):
    document = _swagger2("/f", [{"name": "note", "in": "formData", "type": "string"}], method="post",
                         top={"consumes": ["application/x-www-form-urlencoded"]})
    operation = _load(tmp_path, document)
    assert build_baseline(operation, QAData(), ResourcesConfig()).synthesized_upload is False


def test_multipart_part_content_type_from_encoding(tmp_path, echo, transport):
    body = {"required": True, "content": {"multipart/form-data": {
        "schema": {"type": "object", "properties": {"meta": {"type": "object"}}},
        "encoding": {"meta": {"contentType": "application/json"}},
    }}}
    operation = _load(tmp_path, _oas3("/m", method="post", body=body))
    execute(transport, operation, {"body": {"meta": {"a": 1}}})
    parts = parse_multipart(echo.last.header("Content-Type"), echo.last.body)
    assert [(p["name"], p["content_type"], p["data"]) for p in parts] == [
        ("meta", "application/json", b'{"a": 1}'),
    ]


# -- raw malformed bodies -----------------------------------------------------

def test_malformed_json_bytes_reach_the_server_unquoted(tmp_path, echo, transport):
    body = {"required": True, "content": {"application/json": {"schema": {"type": "object"}}}}
    operation = _load(tmp_path, _oas3("/j", method="post", body=body))
    execute(transport, operation, {"body": '{"broken": ', "headers": {"Content-Type": "application/json"}})
    assert echo.last.body == b'{"broken": '
    assert echo.last.header("Content-Type") == "application/json"


def test_a_wrong_typed_bare_string_is_valid_json_of_the_wrong_type(tmp_path, echo, transport):
    body = {"required": True, "content": {"application/json": {"schema": {"type": "object"}}}}
    operation = _load(tmp_path, _oas3("/j", method="post", body=body))
    execute(transport, operation, {"body": "not_an_object"})
    assert echo.last.body == b'"not_an_object"'
    assert echo.last.header("Content-Type") == "application/json"


def test_raw_string_on_a_urlencoded_operation_is_sent_verbatim(tmp_path, echo, transport):
    body = {"required": True, "content": {"application/x-www-form-urlencoded": {"schema": {"type": "object"}}}}
    operation = _load(tmp_path, _oas3("/f", method="post", body=body))
    execute(transport, operation, {"body": "not_an_object"})
    assert echo.last.body == b"not_an_object"
    assert echo.last.header("Content-Type") == "application/x-www-form-urlencoded"


# -- content negotiation ------------------------------------------------------

def _responses(*types):
    return {"200": {"description": "ok", "content": {t: {"schema": {"type": "object"}} for t in types}}}


def test_accept_prefers_json_when_declared_else_first_declared(tmp_path, echo, transport):
    for types, expected in [
        (("application/xml", "application/json"), "application/json"),
        (("application/xml", "text/plain"), "application/xml"),
        (("application/vnd.api+json", "application/xml"), "application/vnd.api+json"),
    ]:
        operation = _load(tmp_path, _oas3("/a", responses=_responses(*types)))
        execute(transport, operation, {})
        assert echo.last.header("Accept") == expected


def test_a_case_supplied_accept_wins_and_no_declared_body_sends_no_accept(tmp_path, echo, transport):
    operation = _load(tmp_path, _oas3("/a", responses=_responses("application/json")))
    execute(transport, operation, {"headers": {"accept": "text/csv"}})
    assert [v for k, v in echo.last.headers if k.lower() == "accept"] == ["text/csv"]
    bare = _load(tmp_path, _oas3("/a"))
    execute(transport, bare, {})
    assert echo.last.header("Accept") == "*/*"  # Playwright's own default; the contract declared nothing


def test_content_type_is_the_contracts_chosen_request_media_type(tmp_path, echo, transport):
    for consumes, expected in [
        (["application/xml", "application/json"], "application/json"),
        (["application/vnd.api+json"], "application/vnd.api+json"),
        (["application/merge-patch+json", "application/json"], "application/json"),
    ]:
        document = _swagger2("/c", [{"name": "b", "in": "body", "schema": {"type": "object"}}], method="post",
                             extra={"consumes": consumes})
        operation = _load(tmp_path, document)
        assert operation.request_body_content_type == expected
        execute(transport, operation, {"body": {"a": 1}})
        assert echo.last.header("Content-Type") == expected
        assert json.loads(echo.last.body) == {"a": 1}


def test_an_unencodable_media_type_is_a_request_construction_error_not_a_send(tmp_path, echo, transport):
    document = _swagger2("/c", [{"name": "b", "in": "body", "schema": {"type": "object"}}], method="post",
                         extra={"consumes": ["application/xml"]})
    operation = _load(tmp_path, document)
    before = len(echo.received)
    with pytest.raises(RequestConstructionError, match="application/xml"):
        execute(transport, operation, {"body": {"a": 1}})
    assert len(echo.received) == before


# -- request construction errors ---------------------------------------------

def test_missing_path_value_is_a_construction_error_and_still_a_key_error(tmp_path, transport):
    operation = _load(tmp_path, _oas3("/items/{id}", [{"name": "id", "in": "path", "required": True,
                                                         "schema": {"type": "string"}}]))
    with pytest.raises(RequestConstructionError) as excinfo:
        execute(transport, operation, {"path": {}})
    assert isinstance(excinfo.value, KeyError)
    assert "{id}" in str(excinfo.value)


@pytest.mark.parametrize("parameter,request_,match", [
    ({"name": "c", "in": "query", "schema": {"type": "object"}, "style": "deepObject", "explode": False},
     {"query": {"c": {"a": 1}}}, "deepObject"),
    ({"name": "c", "in": "query", "schema": ARRAY}, {"query": {"c": [["nested"], "x"]}}, "nests"),
])
def test_unserializable_shapes_are_construction_errors_before_sending(tmp_path, echo, transport,
                                                                       parameter, request_, match):
    operation = _load(tmp_path, _oas3("/q", [parameter]))
    before = len(echo.received)
    with pytest.raises(RequestConstructionError, match=match):
        execute(transport, operation, request_)
    assert len(echo.received) == before


def test_a_style_with_no_query_wire_form_is_a_construction_error():
    from vqa.execution.transport import encode_query, serialize_header_value, serialize_path_value

    with pytest.raises(RequestConstructionError, match="unsupported query array style"):
        encode_query({"c": ["a"]}, {"c": ("label", None)})
    with pytest.raises(RequestConstructionError, match="multi"):
        serialize_path_value("id", ["a"], (None, None, "multi"))
    with pytest.raises(RequestConstructionError, match="multi"):
        serialize_header_value("X", ["a"], (None, None, "multi"))
