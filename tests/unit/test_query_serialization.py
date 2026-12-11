"""Focused contract-to-request evidence for query-array serialization."""

from __future__ import annotations

import json
from urllib.parse import parse_qsl

import pytest

from vqa.contract import load_contract
from vqa.contract.swagger2 import convert_swagger2_to_openapi3
from vqa.execution.request_exec import execute
from vqa.execution.transport import Response


class _RecordingTransport:
    def __init__(self) -> None:
        self.query = None

    def send(self, method, path, **kwargs):
        self.query = kwargs.get("query")
        return Response(status=200, headers={}, body=None, elapsed_ms=0)


def _operation(tmp_path, parameter):
    document = {
        "openapi": "3.0.3",
        "info": {"title": "serialization", "version": "1"},
        "paths": {"/search": {"get": {
            "operationId": "search",
            "parameters": [parameter],
            "responses": {"200": {"description": "ok"}},
        }}},
    }
    path = tmp_path / "openapi.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return load_contract(path).get("search")


@pytest.mark.parametrize("style,explode,expected", [
    (None, None, [("ids", "1"), ("ids", "2")]),
    ("form", True, [("ids", "1"), ("ids", "2")]),
    ("form", False, [("ids", "1,2")]),
    ("spaceDelimited", False, [("ids", "1 2")]),
    ("pipeDelimited", False, [("ids", "1|2")]),
])
def test_openapi_style_and_explode_survive_loading_and_request_construction(
    tmp_path, style, explode, expected,
):
    parameter = {
        "name": "ids", "in": "query",
        "schema": {"type": "array", "items": {"type": "integer"}},
    }
    if style is not None:
        parameter["style"] = style
    if explode is not None:
        parameter["explode"] = explode
    operation = _operation(tmp_path, parameter)
    transport = _RecordingTransport()

    execute(transport, operation, {"query": {"ids": [1, 2]}})

    assert parse_qsl(transport.query, keep_blank_values=True) == expected


@pytest.mark.parametrize("collection_format,expected", [
    ("multi", [("ids", "1"), ("ids", "2")]),
    ("csv", [("ids", "1,2")]),
    ("ssv", [("ids", "1 2")]),
    ("tsv", [("ids", "1\t2")]),
    ("pipes", [("ids", "1|2")]),
])
def test_swagger_collection_format_survives_conversion_loading_and_request_construction(
    tmp_path, collection_format, expected,
):
    document = convert_swagger2_to_openapi3({
        "swagger": "2.0",
        "info": {"title": "serialization", "version": "1"},
        "paths": {"/search": {"get": {
            "operationId": "search",
            "parameters": [{
                "name": "ids", "in": "query", "type": "array",
                "items": {"type": "integer"}, "collectionFormat": collection_format,
            }],
            "responses": {"200": {"description": "ok"}},
        }}},
    })
    path = tmp_path / "converted.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    operation = load_contract(path).get("search")
    transport = _RecordingTransport()

    execute(transport, operation, {"query": {"ids": [1, 2]}})

    assert parse_qsl(transport.query, keep_blank_values=True) == expected
