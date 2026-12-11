"""G10 -- documented-example replay (plan time only -- execution rides the
existing _run_single_call path via metadata["expect"], already covered by
G1/G2/G3/G6's own execution tests)."""

from vqa.contract.model import Operation, Parameter, ResponseSpec
from vqa.rules import doc_example_replay


def test_no_response_example_is_skipped():
    op = Operation(
        operation_id="createWidget",
        method="POST",
        path="/widgets",
        request_body_schema={"type": "object", "properties": {"app_id": {"type": "string"}}, "required": ["app_id"]},
        request_body_required=True,
        responses={"201": ResponseSpec("201", schema={"type": "object"})},  # no example
    )
    result = doc_example_replay.generate(op)
    assert result.tests == []
    assert len(result.skips) == 1
    assert "no documented example" in result.skips[0].reason


def test_full_example_produces_a_replay_test():
    op = Operation(
        operation_id="createWidget",
        method="POST",
        path="/widgets",
        request_body_schema={
            "type": "object",
            "properties": {"app_id": {"type": "string", "example": "app_123"}},
            "required": ["app_id"],
            "example": {"app_id": "app_123"},
        },
        request_body_required=True,
        responses={
            "201": ResponseSpec(
                "201",
                schema={
                    "type": "object",
                    "example": {"widget_id": "w_example", "status": "draft"},
                },
            )
        },
    )
    result = doc_example_replay.generate(op)
    assert len(result.tests) == 1
    test = result.tests[0]
    assert test.test_id == "createWidget.doc_example"
    assert test.expected_status == 201
    assert test.blocked is False
    assert test.request["body"] == {"app_id": "app_123"}
    assert test.metadata["expect"] == {"status": 201, "body": {"widget_id": "w_example", "status": "draft"}}


def test_example_missing_a_required_field_is_blocked_not_silently_patched():
    op = Operation(
        operation_id="createWidget",
        method="POST",
        path="/widgets",
        request_body_schema={
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "label": {"type": "string"},
            },
            "required": ["app_id", "label"],
            "example": {"app_id": "app_123"},  # missing "label"
        },
        request_body_required=True,
        responses={"201": ResponseSpec("201", schema={"type": "object", "example": {"widget_id": "w1"}})},
    )
    result = doc_example_replay.generate(op)
    assert len(result.tests) == 1
    test = result.tests[0]
    assert test.blocked is True
    assert "label" in test.blocked_reason


def test_required_path_parameter_with_no_example_is_skipped():
    op = Operation(
        operation_id="getWidget",
        method="GET",
        path="/widgets/{widget_id}",
        parameters=(Parameter(name="widget_id", location="path", required=True, schema={"type": "string"}),),
        responses={"200": ResponseSpec("200", schema={"type": "object", "example": {"widget_id": "w1"}})},
    )
    result = doc_example_replay.generate(op)
    assert result.tests == []
    assert any("widget_id" in s.reason for s in result.skips)


def test_path_parameter_example_is_used_when_present():
    op = Operation(
        operation_id="getWidget",
        method="GET",
        path="/widgets/{widget_id}",
        parameters=(
            Parameter(name="widget_id", location="path", required=True, schema={"type": "string", "example": "w_example"}),
        ),
        responses={"200": ResponseSpec("200", schema={"type": "object", "example": {"widget_id": "w_example"}})},
    )
    result = doc_example_replay.generate(op)
    assert len(result.tests) == 1
    assert result.tests[0].request["path"] == {"widget_id": "w_example"}


def test_multiple_2xx_is_skipped():
    op = Operation(
        operation_id="weird",
        method="POST",
        path="/weird",
        responses={"200": ResponseSpec("200"), "201": ResponseSpec("201")},
    )
    result = doc_example_replay.generate(op)
    assert result.tests == []
    assert "no single declared 2xx" in result.skips[0].reason


def test_optional_body_with_no_example_is_not_blocked():
    op = Operation(
        operation_id="createWidget",
        method="POST",
        path="/widgets",
        request_body_schema={"type": "object", "properties": {"note": {"type": "string"}}},
        request_body_required=False,
        responses={"201": ResponseSpec("201", schema={"type": "object", "example": {"widget_id": "w1"}})},
    )
    result = doc_example_replay.generate(op)
    assert len(result.tests) == 1
    assert result.tests[0].request["body"] is None
