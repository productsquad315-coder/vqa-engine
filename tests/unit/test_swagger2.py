"""Swagger 2.0 conversion remains explicit, conservative, and reviewable."""

import pytest

from vqa.contract.swagger2 import Swagger2ConversionError, convert_swagger2_to_openapi3


def test_converts_common_swagger2_shapes_to_openapi3():
    converted = convert_swagger2_to_openapi3({
        "swagger": "2.0",
        "info": {"title": "Pets", "version": "1"},
        "host": "api.example.test",
        "basePath": "/v2",
        "schemes": ["https"],
        "consumes": ["application/json"],
        "produces": ["application/json"],
        "securityDefinitions": {"token": {"type": "apiKey", "name": "X-Token", "in": "header"}},
        "definitions": {"Pet": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}},
        "paths": {
            "/pets/{id}": {
                "parameters": [{"name": "id", "in": "path", "required": True, "type": "integer", "format": "int64"}],
                "post": {
                    "operationId": "updatePet",
                    "security": [{"token": []}],
                    "parameters": [{"name": "pet", "in": "body", "required": True, "schema": {"$ref": "#/definitions/Pet"}}],
                    "responses": {"200": {"description": "updated", "schema": {"$ref": "#/definitions/Pet"}}},
                },
            },
        },
    })

    operation = converted["paths"]["/pets/{id}"]["post"]
    assert converted["openapi"] == "3.0.3"
    assert converted["servers"] == [{"url": "https://api.example.test/v2"}]
    assert operation["parameters"] == [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer", "format": "int64"}}]
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Pet"}
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Pet"}
    assert converted["components"]["securitySchemes"]["token"] == {"type": "apiKey", "name": "X-Token", "in": "header"}


def test_converts_form_parameters_into_a_request_body():
    converted = convert_swagger2_to_openapi3({
        "swagger": "2.0", "info": {"title": "Upload", "version": "1"}, "paths": {
            "/upload": {"post": {"operationId": "upload", "consumes": ["application/x-www-form-urlencoded"], "parameters": [
                {"name": "title", "in": "formData", "required": True, "type": "string"},
            ], "responses": {"204": {"description": "done"}}}},
        },
    })
    body = converted["paths"]["/upload"]["post"]["requestBody"]
    assert body["required"] is True
    assert body["content"]["application/x-www-form-urlencoded"]["schema"] == {
        "type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"],
    }


def test_rejects_a_non_swagger2_document():
    with pytest.raises(Swagger2ConversionError, match="Swagger 2.0"):
        convert_swagger2_to_openapi3({"openapi": "3.0.3", "info": {}, "paths": {}})


def _spec(parameters, *, globals_=None, consumes=None):
    spec = {
        "swagger": "2.0", "info": {"title": "Example", "version": "1"},
        "paths": {"/items/{id}": {"post": {
            "parameters": parameters, "responses": {"200": {"description": "ok"}},
        }}},
    }
    if globals_ is not None:
        spec["parameters"] = globals_
    if consumes is not None:
        spec["consumes"] = consumes
    return spec


def test_global_body_parameter_ref_becomes_request_body_and_alias_resolves():
    spec = _spec(
        [{"$ref": "#/parameters/PayloadAlias"}],
        globals_={
            "PayloadAlias": {"$ref": "#/parameters/Payload"},
            "Payload": {"name": "item", "in": "body", "required": True,
                        "schema": {"$ref": "#/definitions/Item"}},
        },
    )
    spec["definitions"] = {"Item": {"type": "object"}}
    converted = convert_swagger2_to_openapi3(spec)
    operation = converted["paths"]["/items/{id}"]["post"]
    assert "parameters" not in operation
    assert operation["requestBody"]["required"] is True
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Item",
    }
    assert "parameters" not in converted.get("components", {})


def test_global_non_body_ref_keeps_a_valid_component_reference():
    spec = _spec(
        [{"$ref": "#/parameters/Ids"}],
        globals_={"Ids": {"name": "ids", "in": "query", "type": "array",
                         "items": {"type": "integer"}, "collectionFormat": "multi"}},
    )
    converted = convert_swagger2_to_openapi3(spec)
    assert converted["paths"]["/items/{id}"]["post"]["parameters"] == [
        {"$ref": "#/components/parameters/Ids"},
    ]
    assert converted["components"]["parameters"]["Ids"]["style"] == "form"
    assert converted["components"]["parameters"]["Ids"]["explode"] is True


def test_path_level_global_body_ref_is_moved_into_each_operation():
    spec = _spec([], globals_={"Payload": {"name": "payload", "in": "body",
                                           "schema": {"type": "object"}}})
    spec["paths"]["/items/{id}"]["parameters"] = [{"$ref": "#/parameters/Payload"}]
    operation = convert_swagger2_to_openapi3(spec)["paths"]["/items/{id}"]["post"]
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {"type": "object"}
    assert "parameters" not in operation


@pytest.mark.parametrize("location,fmt,style,explode", [
    ("query", "csv", "form", False),
    ("query", "multi", "form", True),
    ("query", "ssv", "spaceDelimited", False),
    ("query", "pipes", "pipeDelimited", False),
    ("path", "csv", "simple", False),
    ("header", "csv", "simple", False),
])
def test_array_collection_format_respects_location(location, fmt, style, explode):
    parameter = {"name": "id" if location == "path" else "ids", "in": location,
                 "type": "array", "items": {"type": "integer"}, "collectionFormat": fmt}
    if location == "path":
        parameter["required"] = True
    converted = convert_swagger2_to_openapi3(_spec([parameter]))
    result = converted["paths"]["/items/{id}"]["post"]["parameters"][0]
    assert (result["style"], result["explode"]) == (style, explode)
    assert "collectionFormat" not in result


def test_query_tsv_is_preserved_losslessly_in_a_namespaced_extension():
    converted = convert_swagger2_to_openapi3(_spec([{
        "name": "ids", "in": "query", "type": "array",
        "items": {"type": "integer"}, "collectionFormat": "tsv",
    }]))
    result = converted["paths"]["/items/{id}"]["post"]["parameters"][0]
    assert (result["style"], result["explode"]) == ("form", False)
    assert result["x-vqa-collection-format"] == "tsv"


def test_file_form_parameter_uses_multipart_and_binary_schema():
    converted = convert_swagger2_to_openapi3(_spec([
        {"name": "upload", "in": "formData", "type": "file", "required": True},
        {"name": "tags", "in": "formData", "type": "array",
         "items": {"type": "string"}, "collectionFormat": "multi"},
    ]))
    body = converted["paths"]["/items/{id}"]["post"]["requestBody"]
    assert list(body["content"]) == ["multipart/form-data"]
    content = body["content"]["multipart/form-data"]
    assert content["schema"]["properties"]["upload"] == {"type": "string", "format": "binary"}
    assert content["encoding"]["tags"] == {"style": "form", "explode": True}


def test_global_response_ref_and_file_response_remain_valid():
    spec = _spec([])
    spec["produces"] = ["application/octet-stream"]
    spec["responses"] = {"Download": {"description": "download", "schema": {"type": "file"}}}
    spec["paths"]["/items/{id}"]["post"]["responses"] = {
        "200": {"$ref": "#/responses/Download"},
    }
    converted = convert_swagger2_to_openapi3(spec)
    assert converted["paths"]["/items/{id}"]["post"]["responses"]["200"] == {
        "$ref": "#/components/responses/Download",
    }
    assert converted["components"]["responses"]["Download"]["content"]["application/octet-stream"]["schema"] == {
        "type": "string", "format": "binary",
    }


@pytest.mark.parametrize("parameters,globals_,consumes,diagnostic", [
    ([{"$ref": "#/parameters/Missing"}], {}, None, "unresolved parameter reference"),
    ([{"$ref": "#/parameters/A"}], {"A": {"$ref": "#/parameters/B"},
                                     "B": {"$ref": "#/parameters/A"}}, None, "cyclic parameter reference"),
    ([{"name": "first", "in": "body", "schema": {"type": "object"}},
      {"name": "second", "in": "body", "schema": {"type": "object"}}], None, None,
     "multiple body parameters"),
    ([{"name": "body", "in": "body", "schema": {"type": "object"}},
      {"name": "file", "in": "formData", "type": "file"}], None, None,
     "body and formData"),
    ([{"name": "file", "in": "formData", "type": "file"}], None,
     ["application/x-www-form-urlencoded"], "multipart/form-data"),
    ([{"name": "ids", "in": "header", "type": "array", "items": {"type": "integer"},
       "collectionFormat": "multi"}], None, None, "no safe OpenAPI"),
    ([{"name": "file", "in": "query", "type": "file"}], None, None, "file parameters must use formData"),
    ([{"name": "body", "in": "body"}], None, None, "body parameter needs"),
])
def test_unsupported_shapes_fail_with_diagnostic(parameters, globals_, consumes, diagnostic):
    with pytest.raises(Swagger2ConversionError, match=diagnostic):
        convert_swagger2_to_openapi3(_spec(parameters, globals_=globals_, consumes=consumes))


def test_unresolved_schema_ref_fails_instead_of_emitting_a_broken_document():
    spec = _spec([{"name": "payload", "in": "body",
                   "schema": {"$ref": "#/definitions/Missing"}}])
    with pytest.raises(Swagger2ConversionError, match="unresolved local reference"):
        convert_swagger2_to_openapi3(spec)


@pytest.mark.parametrize("schema,diagnostic", [
    ({"type": "array", "items": {"type": "file"}}, "Swagger file schema"),
    ({"type": "object", "discriminator": "kind"}, "string discriminator"),
])
def test_unsupported_schema_shapes_get_diagnostics(schema, diagnostic):
    spec = _spec([{"name": "payload", "in": "body", "schema": schema}])
    with pytest.raises(Swagger2ConversionError, match=diagnostic):
        convert_swagger2_to_openapi3(spec)


def test_boolean_exclusive_bounds_convert_unchanged():
    """The converted draft is OpenAPI 3.0.3, which spells exclusivity exactly
    like Swagger 2 does (a boolean beside minimum/maximum), so there is nothing
    to refuse."""
    schema = {"type": "integer", "minimum": 1, "exclusiveMinimum": True, "maximum": 9, "exclusiveMaximum": False}
    converted = convert_swagger2_to_openapi3(_spec([{"name": "payload", "in": "body", "schema": schema}]))
    body = converted["paths"]["/items/{id}"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert body == schema


def test_duplicate_path_and_operation_parameter_requires_review():
    parameter = {"name": "id", "in": "path", "required": True, "type": "string"}
    spec = _spec([parameter])
    spec["paths"]["/items/{id}"]["parameters"] = [parameter]
    with pytest.raises(Swagger2ConversionError, match="duplicate parameter"):
        convert_swagger2_to_openapi3(spec)


# -- x-nullable ---------------------------------------------------------------


def _document_with_nullable_field():
    return {
        "swagger": "2.0",
        "info": {"title": "Nullable", "version": "1"},
        "consumes": ["application/json"],
        "produces": ["application/json"],
        "definitions": {
            "Owner": {"type": "object", "properties": {"id": {"type": "integer"}}},
            "Thing": {
                "type": "object", "required": ["nickname", "owner"],
                "properties": {
                    "nickname": {"type": "string", "x-nullable": True},
                    "strict": {"type": "string", "x-nullable": False},
                    "owner": {"$ref": "#/definitions/Owner", "x-nullable": True},
                },
            },
        },
        "paths": {"/things": {"post": {
            "operationId": "createThing",
            "parameters": [{"name": "body", "in": "body", "required": True, "schema": {"$ref": "#/definitions/Thing"}}],
            "responses": {"200": {"description": "ok"}},
        }}},
    }


def test_x_nullable_on_a_typed_schema_becomes_openapi3_nullable():
    properties = convert_swagger2_to_openapi3(_document_with_nullable_field())["components"]["schemas"]["Thing"]["properties"]

    assert properties["nickname"] == {"type": "string", "nullable": True}
    assert properties["strict"] == {"type": "string", "x-nullable": False}


def test_x_nullable_beside_a_ref_is_left_alone_because_openapi3_would_ignore_it():
    properties = convert_swagger2_to_openapi3(_document_with_nullable_field())["components"]["schemas"]["Thing"]["properties"]

    assert properties["owner"] == {"$ref": "#/components/schemas/Owner", "x-nullable": True}


def test_a_nullable_swagger2_field_is_not_probed_with_a_must_reject_null(tmp_path):
    import json

    from vqa.baseline import QAData, build_baseline
    from vqa.config import ResourcesConfig
    from vqa.contract import load_contract
    from vqa.rules import invalid_value

    path = tmp_path / "converted.json"
    path.write_text(json.dumps(convert_swagger2_to_openapi3(_document_with_nullable_field())), encoding="utf-8")
    operation = load_contract(path).get("createThing")
    result = invalid_value.generate(
        operation, build_baseline(operation, QAData(), ResourcesConfig()), 422,
    )

    probed_null = {t.metadata.get("field") for t in result.tests if t.metadata.get("variant") == "null"}
    assert "body.nickname" not in probed_null
