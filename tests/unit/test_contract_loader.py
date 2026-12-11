from pathlib import Path

import pytest

from vqa.contract import SpecLoadError, load_contract

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def test_loads_all_operations_in_spec_document_order():
    contract = load_contract(FIXTURE_SPEC)
    ids = [op.operation_id for op in contract.operations]
    assert ids == [
        "healthCheck",
        "createWidget",
        "getWidget",
        "patchWidget",
        "deleteWidget",
        "getWidgetAudit",
    ]


def test_path_level_parameters_are_inherited():
    contract = load_contract(FIXTURE_SPEC)
    op = contract.get("getWidget")
    field_paths = {p.field_path for p in op.parameters}
    assert "path.widget_id" in field_paths
    assert "query.verbose" in field_paths


def test_request_body_schema_is_fully_dereferenced():
    contract = load_contract(FIXTURE_SPEC)
    op = contract.get("createWidget")
    assert op.request_body_required is True
    schema = op.request_body_schema
    assert schema["required"] == ["app_id", "label", "quantity", "asset_type", "metadata"]
    # nested $ref (metadata -> object with its own `required`) must be resolved too
    assert schema["properties"]["metadata"]["required"] == ["note"]


def test_responses_map_status_to_schema_and_content_type():
    contract = load_contract(FIXTURE_SPEC)
    op = contract.get("createWidget")
    assert set(op.responses.keys()) == {"201", "422"}
    assert op.responses["201"].content_type == "application/json"
    assert op.responses["201"].schema["required"] == ["widget_id", "app_id", "status"]
    assert op.success_statuses == ("201",)


def test_bodyless_response_has_no_schema():
    contract = load_contract(FIXTURE_SPEC)
    op = contract.get("deleteWidget")
    assert op.responses["204"].has_body is False


def test_unknown_spec_file_raises_spec_load_error(tmp_path):
    with pytest.raises(SpecLoadError):
        load_contract(tmp_path / "does_not_exist.json")


def test_contract_get_unknown_operation_raises_keyerror():
    contract = load_contract(FIXTURE_SPEC)
    with pytest.raises(KeyError):
        contract.get("noSuchOperation")


# -- G13: auth_headers resolution ------------------------------------------------


def _spec_with_security(tmp_path, *, global_security=None, paths_extra=None):
    import json

    spec = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
                "BearerAuth": {"type": "http", "scheme": "bearer"},
                "BasicAuth": {"type": "http", "scheme": "basic"},
                "QueryKeyAuth": {"type": "apiKey", "in": "query", "name": "api_key"},
                "OAuth2Auth": {"type": "oauth2", "flows": {}},
            },
        },
        "paths": paths_extra or {},
    }
    if global_security is not None:
        spec["security"] = global_security
    p = tmp_path / "openapi.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    return p


def _op(tmp_path, security_block, global_security=None):
    from vqa.contract import load_contract

    paths = {
        "/x": {
            "get": {
                "operationId": "opX",
                "responses": {"200": {"description": "ok"}},
                **({"security": security_block} if security_block is not None else {}),
            }
        }
    }
    spec_path = _spec_with_security(tmp_path, global_security=global_security, paths_extra=paths)
    return load_contract(spec_path).get("opX")


def test_operation_inherits_global_apikey_security(tmp_path):
    op = _op(tmp_path, security_block=None, global_security=[{"ApiKeyAuth": []}])
    assert op.auth_headers == ("X-API-Key",)


def test_operation_level_security_overrides_the_global_default(tmp_path):
    op = _op(tmp_path, security_block=[{"BearerAuth": []}], global_security=[{"ApiKeyAuth": []}])
    assert op.auth_headers == ("Authorization",)


def test_explicit_empty_security_means_no_auth_required(tmp_path):
    op = _op(tmp_path, security_block=[], global_security=[{"ApiKeyAuth": []}])
    assert op.auth_headers == ()


def test_no_security_anywhere_means_no_auth_headers(tmp_path):
    op = _op(tmp_path, security_block=None, global_security=None)
    assert op.auth_headers == ()


def test_basic_auth_also_resolves_to_authorization_header(tmp_path):
    op = _op(tmp_path, security_block=[{"BasicAuth": []}])
    assert op.auth_headers == ("Authorization",)


def test_multiple_schemes_anded_in_one_requirement_both_resolve(tmp_path):
    op = _op(tmp_path, security_block=[{"ApiKeyAuth": [], "BearerAuth": []}])
    assert set(op.auth_headers) == {"X-API-Key", "Authorization"}


def test_ord_alternative_requirements_are_skipped_as_ambiguous(tmp_path):
    op = _op(tmp_path, security_block=[{"ApiKeyAuth": []}, {"BearerAuth": []}])
    assert op.auth_headers == ()


def test_unsupported_scheme_type_skips_the_whole_operation(tmp_path):
    op = _op(tmp_path, security_block=[{"OAuth2Auth": []}])
    assert op.auth_headers == ()


def test_apikey_in_query_is_not_supported_and_skips(tmp_path):
    op = _op(tmp_path, security_block=[{"QueryKeyAuth": []}])
    assert op.auth_headers == ()
