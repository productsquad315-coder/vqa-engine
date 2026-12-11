"""The conversion-loss report and how a blocking entry reaches the Operation."""

from __future__ import annotations

import json

import pytest

from vqa.contract import (
    convert_swagger2_to_openapi3,
    convert_swagger2_with_report,
    load_contract,
    operation_conversion_block_reason,
)
from vqa.contract.swagger2 import Swagger2ConversionError


def _doc(parameters, **operation):
    return {
        "swagger": "2.0", "info": {"title": "t", "version": "1"},
        "paths": {"/x/{id}": {"post": {
            "operationId": "op", "parameters": parameters, "responses": {"200": {"description": "ok"}}, **operation,
        }}},
    }


ID = {"name": "id", "in": "path", "required": True, "type": "string"}


def _load(tmp_path, converted):
    path = tmp_path / "o.json"
    path.write_text(json.dumps(converted), encoding="utf-8")
    return load_contract(path).get("op")


def test_report_mode_is_a_superset_of_strict_mode_on_clean_contracts():
    document = _doc([ID, {"name": "q", "in": "query", "type": "string"}])
    converted, report = convert_swagger2_with_report(document)
    stripped = json.loads(json.dumps(converted))
    stripped["paths"]["/x/{id}"]["post"].pop("x-vqa-conversion")
    assert stripped == convert_swagger2_to_openapi3(document)
    assert report.entries == [] and report.operations == ["POST /x/{id}"]


@pytest.mark.parametrize("parameter,required,kind", [
    ({"name": "X-Many", "in": "header", "type": "array", "items": {"type": "string"},
      "collectionFormat": "multi", "required": True}, True, "blocking"),
    ({"name": "X-Many", "in": "header", "type": "array", "items": {"type": "string"},
      "collectionFormat": "multi"}, False, "lost"),
])
def test_unsupported_collection_format_blocks_only_when_required(tmp_path, parameter, required, kind):
    with pytest.raises(Swagger2ConversionError, match="no safe OpenAPI"):
        convert_swagger2_to_openapi3(_doc([ID, parameter]))
    converted, report = convert_swagger2_with_report(_doc([ID, parameter]))
    entries = report.for_operation("POST /x/{id}", kind)
    assert len(entries) == 1 and entries[0].location == "parameter header.X-Many"
    operation = _load(tmp_path, converted)
    if required:
        assert operation.conversion_blocking and "X-Many" in operation_conversion_block_reason(operation)
    else:
        assert operation.conversion_blocking == () and operation_conversion_block_reason(operation) is None
        assert operation.conversion_lost and all(p.name != "X-Many" for p in operation.parameters)


def test_path_multi_is_blocking_because_a_path_parameter_is_always_required():
    path_param = {**ID, "type": "array", "items": {"type": "string"}, "collectionFormat": "multi"}
    _, report = convert_swagger2_with_report(_doc([path_param]))
    assert [e.location for e in report.for_operation("POST /x/{id}", "blocking")] == ["parameter path.id"]


def test_tsv_ssv_pipes_survive_in_every_location_via_exact_delimiters():
    expected = {"tsv": "\t", "ssv": " ", "pipes": "|"}
    for fmt, delimiter in expected.items():
        for location in ("path", "header"):
            name = "id" if location == "path" else "X-L"
            parameter = {"name": name, "in": location, "required": True, "type": "array",
                         "items": {"type": "string"}, "collectionFormat": fmt}
            converted = convert_swagger2_to_openapi3(_doc([parameter] if location == "path" else [ID, parameter]))
            result = next(p for p in converted["paths"]["/x/{id}"]["post"]["parameters"] if p["name"] == name)
            assert (result["style"], result["explode"], result["x-vqa-delimiter"]) == ("simple", False, delimiter)


def test_loader_exposes_delimiter_and_body_encoding(tmp_path):
    document = _doc([
        ID, {"name": "X-L", "in": "header", "type": "array", "items": {"type": "string"}, "collectionFormat": "tsv"},
    ])
    operation = _load(tmp_path, convert_swagger2_to_openapi3(document))
    header = next(p for p in operation.parameters if p.name == "X-L")
    assert header.delimiter == "\t" and header.collection_format == "tsv"
    assert header.serialization == ("simple", False, "tsv", "\t")

    form = _doc([ID, {"name": "t", "in": "formData", "type": "array", "items": {"type": "string"},
                      "collectionFormat": "pipes"}], consumes=["application/x-www-form-urlencoded"])
    operation = _load(tmp_path, convert_swagger2_to_openapi3(form))
    assert operation.request_body_encoding["t"]["style"] == "pipeDelimited"


def test_body_form_mix_and_two_bodies_are_blocking_but_the_rest_still_converts(tmp_path):
    mixed = _doc([ID, {"name": "b", "in": "body", "schema": {"type": "object"}},
                  {"name": "f", "in": "formData", "type": "string"}])
    converted, report = convert_swagger2_with_report(mixed)
    assert report.blocked_operations == ["POST /x/{id}"]
    assert "requestBody" in converted["paths"]["/x/{id}"]["post"]
    assert _load(tmp_path, converted).conversion_blocking


def test_unsupported_security_scheme_blocks_the_operations_that_require_it(tmp_path):
    document = _doc([ID], security=[{"odd": []}])
    document["securityDefinitions"] = {"odd": {"type": "oauth2", "flow": "device", "tokenUrl": "https://x.test/t",
                                               "scopes": {}}}
    with pytest.raises(Swagger2ConversionError):
        convert_swagger2_to_openapi3(document)
    converted, report = convert_swagger2_with_report(document)
    assert report.blocked_operations == ["POST /x/{id}"]
    assert _load(tmp_path, converted).conversion_blocking


def test_structural_errors_still_raise_in_report_mode():
    with pytest.raises(Swagger2ConversionError):
        convert_swagger2_with_report({"openapi": "3.0.3"})
    with pytest.raises(Swagger2ConversionError, match="path parameters must be required"):
        convert_swagger2_with_report(_doc([{"name": "id", "in": "path", "type": "string"}]))


def test_report_is_machine_readable_json():
    _, report = convert_swagger2_with_report(_doc([ID, {"name": "X", "in": "header", "required": True, "type": "array",
                                                        "items": {"type": "string"}, "collectionFormat": "multi"}]))
    data = json.loads(json.dumps(report.to_dict()))
    assert data["summary"]["blocking"] == 1 and data["summary"]["blocked_operations"] == 1
    assert data["operations"]["POST /x/{id}"]["blocking"][0]["location"] == "parameter header.X"


def test_a_file_type_inside_a_definition_is_reported_and_approximated_instead_of_aborting():
    from vqa.contract.swagger2 import Swagger2ConversionError, convert_swagger2_to_openapi3, convert_swagger2_with_report

    document = {
        "swagger": "2.0", "info": {"title": "t", "version": "1"},
        "definitions": {"Upload": {"type": "object", "properties": {"blob": {"type": "file"}}}},
        "paths": {"/ping": {"get": {"operationId": "ping", "responses": {"200": {"description": "ok"}}}}},
    }

    converted, report = convert_swagger2_with_report(document)

    assert converted["components"]["schemas"]["Upload"]["properties"]["blob"] == {"type": "string", "format": "binary"}
    assert any(e.kind == "approximated" and "type: file" in e.text() for e in report.entries)
    assert not report.has_blocking
    with pytest.raises(Swagger2ConversionError, match="file schema"):
        convert_swagger2_to_openapi3(document)  # the strict converter keeps refusing it
