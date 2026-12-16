"""Generated happy paths cannot accuse an API with invalid local inputs."""

from vqa.baseline import Baseline
from vqa.baseline.validity import validate_positive_request
from vqa.contract import Operation, Parameter, ResponseSpec
from vqa.config import ResourcesConfig
from vqa.rules.happy_path import generate


def _operation() -> Operation:
    return Operation(
        operation_id="createItem", method="POST", path="/items",
        parameters=(Parameter("count", "query", True, {"type": "integer", "minimum": 1}),),
        request_body_schema={"type": "object", "required": ["name"], "properties": {
            "name": {"type": "string", "minLength": 3},
        }}, request_body_required=True,
        responses={"201": ResponseSpec("201")},
    )


def test_invalid_spec_example_blocks_generated_happy_path():
    baseline = Baseline(operation_id="createItem", query={"count": 0}, body={"name": "x"}, has_body=True)
    test = generate(_operation(), baseline).tests[0]
    assert test.blocked
    assert "query.count" in test.blocked_reason
    assert "body.name" in test.blocked_reason


def test_valid_request_remains_executable_and_records_expectation_source():
    baseline = Baseline(operation_id="createItem", query={"count": 1}, body={"name": "item"}, has_body=True)
    resources = ResourcesConfig.model_validate({
        "resources": {"item": {"created_by": ["createItem"], "id": "$.id",
                                  "cleanup": {"operation": "deleteItem", "path": {"id": "{id}"}}}}
    })
    test = generate(_operation(), baseline, resources).tests[0]
    assert not test.blocked
    assert test.metadata["expectation_source"] == "single declared success response"


def test_generated_write_without_reviewed_cleanup_is_blocked():
    baseline = Baseline(operation_id="createItem", query={"count": 1}, body={"name": "item"}, has_body=True)
    test = generate(_operation(), baseline, ResourcesConfig()).tests[0]
    assert test.blocked
    assert "no reviewed Govi Testing Engine resource ownership" in test.blocked_reason


def test_fixture_placeholder_waits_for_runtime_validation():
    operation = Operation(
        operation_id="readItem", method="GET", path="/items/{id}",
        parameters=(Parameter("id", "path", True, {"type": "integer"}),),
    )
    assert validate_positive_request(operation, {"path": {"id": "<fixture:item>"}}) == []
    assert validate_positive_request(operation, {"path": {"id": "abc"}})
