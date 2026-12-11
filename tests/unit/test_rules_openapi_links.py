from vqa.contract import ContractModel, LinkSpec, Operation, Parameter, ResponseSpec
from vqa.rules.openapi_links import generate
from vqa.config import ResourcesConfig


def test_generates_a_workflow_from_a_body_to_path_openapi_link():
    create = Operation("create", "POST", "/widgets", responses={"201": ResponseSpec("201", links=(LinkSpec("getCreated", "get", {"id": "$response.body#/id"}),))})
    get = Operation("get", "GET", "/widgets/{id}", parameters=(Parameter("id", "path", True),), responses={"200": ResponseSpec("200")})
    resources = ResourcesConfig.model_validate({"resources": {"widget": {
        "created_by": ["create"], "id": "$.id",
        "cleanup": {"operation": "delete", "path": {"id": "{id}"}},
    }}})
    [test] = generate(ContractModel("", (create, get)), resources).tests
    assert test.rule == "G21"
    assert test.metadata["workflow_steps"][1]["path"] == {"id": "${link_create_getCreated_id}"}
    assert test.metadata["cleanup"]["path"] == {"id": "${link_create_getCreated_id}"}


def test_mutating_link_without_reviewed_cleanup_is_not_executable():
    create = Operation("create", "POST", "/widgets", responses={"201": ResponseSpec("201", links=(LinkSpec("getCreated", "get", {"id": "$response.body#/id"}),))})
    get = Operation("get", "GET", "/widgets/{id}", parameters=(Parameter("id", "path", True),), responses={"200": ResponseSpec("200")})
    result = generate(ContractModel("", (create, get)), ResourcesConfig())
    assert result.tests == []
    assert "cleanup mapping" in result.skips[0].reason


def test_skips_a_link_on_a_wildcard_response_status():
    create = Operation("create", "POST", "/widgets", responses={"2XX": ResponseSpec("2XX", links=(LinkSpec("getCreated", "get", {"id": "$response.body#/id"}),))})
    get = Operation("get", "GET", "/widgets/{id}", parameters=(Parameter("id", "path", True),), responses={"200": ResponseSpec("200")})
    result = generate(ContractModel("", (create, get)))
    assert result.tests == []
    assert "wildcard" in result.skips[0].reason
